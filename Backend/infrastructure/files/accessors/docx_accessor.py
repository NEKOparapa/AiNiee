import re
import zipfile
from pathlib import Path
from string import ascii_letters, digits

from bs4 import BeautifulSoup, NavigableString, PageElement, Tag

from Backend.infrastructure.files.accessors import zip_util as ZipUtil

_DOCUMENT_PART = "word/document.xml"
_DOCUMENT_RELS = "word/_rels/document.xml.rels"
_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
# 页眉页脚在主文档关系文件里的关系类型后缀
_STORY_REL_SUFFIXES = ("/header", "/footer")
# 兜底枚举时的 part 名模式（rels 未声明的页眉页脚也要覆盖）
_STORY_PART_PATTERN = re.compile(r"word/(header|footer)\d*\.xml")

# 纯排版意义上的空文本，不作为翻译条目
_EMPTY_TEXTS = {"", "\n", " ", "\xa0"}

# 页码类域（PAGE / NUMPAGES），显示结果是 Word 算出来的，不翻译
_PAGE_FIELD_PATTERN = re.compile(r"(?i)\b(?:PAGE|NUMPAGES|SECTIONPAGES|PAGEREF)\b")
# 页码模板里的连接词与分隔符，含全角写法与纯数字占位
_PAGE_FURNITURE_PATTERN = re.compile(
    r"(?i)(?:page|pages|of|p\.?|第|共|页|/|\\|-|–|—|·|\.|:|\d|\s)+"
)


def story_parts_enabled() -> bool:
    """设置页开关：是否翻译页眉页脚（仅作用于 Word 文档）。

    读不到配置时按开启处理；显式关闭才只处理主文档。
    """
    try:
        from Backend.core.config import ConfigMixin
        config = ConfigMixin().load_config() or {}
    except Exception:
        return True
    value = config.get("docx_translate_header_footer")
    return True if value is None else bool(value)


class DocxAccessor:

    _WORD_JOIN_CHARS = frozenset(ascii_letters + digits + "'’-")
    # Word 中合法但不是纯文本的 run 子节点。合并拆分单词时必须原样保留它们，
    # 因此把它们全部视为“特殊内容”，不参与文本搬移。
    _NON_TEXT_TAGS = frozenset({
        "br", "tab", "cr", "ptab",
        "noBreakHyphen", "softHyphen", "sym", "lastRenderedPageBreak",
        "drawing", "object", "pict",
        "footnoteReference", "endnoteReference", "commentReference",
        "fldChar", "instrText", "delText",
    })

    def read_content(self, source_file_path: Path):
        # 兼容旧接口：只返回主文档 part
        return self.read_parts(source_file_path)[_DOCUMENT_PART]

    def write_content(
        self, content: BeautifulSoup, write_file_path: Path,
        source_file_path: Path,
    ):
        # 兼容旧接口：只写回主文档 part
        self.write_parts({_DOCUMENT_PART: content}, write_file_path, source_file_path)

    def read_parts(
        self, source_file_path: Path, include_story: bool | None = None,
    ) -> dict[str, BeautifulSoup]:
        """按固定顺序返回 {part 名: soup}：主文档在前，页眉页脚随后。

        页眉页脚是 OOXML 里的独立 part（word/header1.xml、word/footer1.xml …），
        不在主文档里，多节文档会同时存在 header1..n / footer1..n。顺序按
        document.xml.rels 的声明顺序固定下来，保证读、写两个阶段的条目顺序一致。

        include_story 为 None 时读设置页开关 docx_translate_header_footer。
        """
        if include_story is None:
            include_story = story_parts_enabled()
        with zipfile.ZipFile(source_file_path) as zipf:
            names = set(zipf.namelist())
            part_names = [_DOCUMENT_PART]
            if include_story and _DOCUMENT_RELS in names:
                part_names.extend(self._story_parts(zipf, names))
            parts: dict[str, BeautifulSoup] = {}
            for name in part_names:
                if name not in names or name in parts:
                    continue
                soup = BeautifulSoup(zipf.read(name).decode("utf-8"), "xml")
                # 遍历每个段落并合并相邻且格式相同的 run
                for paragraph in soup.find_all("w:p", recursive=True):
                    self._merge_adjacent_same_style_run(paragraph)
                parts[name] = soup
        return parts

    def write_parts(
        self, parts: dict[str, BeautifulSoup], write_file_path: Path,
        source_file_path: Path,
    ):
        # 只写回 parts 里实际读过的 part：开关关闭时页眉页脚保持源文件原样
        ZipUtil.replace_in_zip_file(
            source_file_path, write_file_path,
            {name: str(soup) for name, soup in parts.items()},
        )

    # ---------- 页眉页脚 part 枚举 ----------

    @staticmethod
    def _story_parts(zipf: zipfile.ZipFile, names: set[str]) -> list[str]:
        rels = BeautifulSoup(zipf.read(_DOCUMENT_RELS).decode("utf-8"), "xml")
        ordered: list[str] = []
        for rel in rels.find_all("Relationship"):
            rel_type = rel.get("Type") or ""
            if not rel_type.endswith(_STORY_REL_SUFFIXES):
                continue
            target = rel.get("Target") or ""
            if not target or (rel.get("TargetMode") or "").lower() == "external":
                continue
            ordered.append(DocxAccessor._normalize_part_name(target))
        # 兜底：rels 里没声明的 header/footer part 也要覆盖，避免漏翻
        declared = set(ordered)
        extras = sorted(
            name for name in names
            if _STORY_PART_PATTERN.fullmatch(name) and name not in declared
        )
        return ordered + extras

    @staticmethod
    def _normalize_part_name(target: str) -> str:
        # rels 里的 Target 相对 word/ 目录，可能是 header1.xml，也可能是 ../word/header1.xml
        target = target.replace("\\", "/").lstrip("/")
        if target.startswith("word/"):
            return target
        parts: list[str] = []
        for piece in ("word/" + target).split("/"):
            if piece in ("", "."):
                continue
            if piece == "..":
                if parts:
                    parts.pop()
                continue
            parts.append(piece)
        return "/".join(parts)

    # ---------- 可翻译文本节点 ----------

    @staticmethod
    def is_translatable_text(value) -> bool:
        return isinstance(value, str) and bool(value.strip()) and value not in _EMPTY_TEXTS

    @staticmethod
    def _w_name(ele: PageElement) -> str | None:
        """返回 w 命名空间下的本地标签名。

        只认 WordprocessingML 命名空间，避免把 DrawingML 的 a:t（文本框、图形里的
        文字）当成正文条目；前缀缺失时退回按 namespace 判断。
        """
        name = getattr(ele, "name", None)
        if not isinstance(name, str):
            return None
        prefix = getattr(ele, "prefix", None)
        namespace = getattr(ele, "namespace", None)
        if namespace == _W_NS:
            return name.rsplit(":", 1)[-1]
        if namespace is None and (prefix == "w" or name.startswith("w:")):
            return name.rsplit(":", 1)[-1]
        return None

    @staticmethod
    def iter_text_tags(soup: BeautifulSoup) -> list[Tag]:
        """按文档顺序返回可翻译的 w:t。

        只跳过“页码类域”的显示结果（PAGE / NUMPAGES / SECTIONPAGES / PAGEREF）：
        这些数字是 Word 算出来的，翻译它只会把页码变成乱码。目录（TOC）、交叉引用等
        其它域里的正文照常翻译，否则整份目录会留在原文。

        含页码域的段落里，页码模板词（"Page" / "of" / "/" / 纯数字等）也跳过，
        避免出现“页 5 / 21”这类夹生译法；同一段里的其它正文照常翻译。
        """
        page_field_texts: set[int] = set()
        # 域可能跨段落（TOC 的 begin..end 包住整份目录），用文档级栈跟踪
        stack: list[list[str]] = []  # [[instr, phase], ...]

        for ele in soup.descendants:
            local = DocxAccessor._w_name(ele)
            if local == "fldChar":
                fld_type = ele.get("w:fldCharType") or ele.get("fldCharType")
                if fld_type == "begin":
                    stack.append(["", "instr"])
                elif fld_type == "separate" and stack:
                    stack[-1][1] = "result"
                elif fld_type == "end" and stack:
                    stack.pop()
            elif local == "instrText":
                if stack and ele.string:
                    stack[-1][0] += ele.string
            elif local == "fldSimple":
                instruction = ele.get("w:instr") or ele.get("instr") or ""
                if _PAGE_FIELD_PATTERN.search(instruction):
                    for text_tag in ele.descendants:
                        if DocxAccessor._w_name(text_tag) == "t":
                            page_field_texts.add(id(text_tag))
            elif local == "t":
                if any(_PAGE_FIELD_PATTERN.search(field[0]) for field in stack):
                    page_field_texts.add(id(ele))

        furniture_texts = DocxAccessor._page_number_furniture(soup)
        result: list[Tag] = []
        for ele in soup.descendants:
            if DocxAccessor._w_name(ele) != "t":
                continue
            if id(ele) in page_field_texts or id(ele) in furniture_texts:
                continue
            result.append(ele)
        return result

    @staticmethod
    def _page_number_furniture(soup: BeautifulSoup) -> set[int]:
        """含 PAGE/NUMPAGES 域的段落里，页码模板用词所在的 w:t 集合。"""
        skip: set[int] = set()
        for paragraph in soup.descendants:
            if DocxAccessor._w_name(paragraph) != "p":
                continue
            instructions: list[str] = []
            for ele in paragraph.descendants:
                local = DocxAccessor._w_name(ele)
                if local == "instrText" and ele.string:
                    instructions.append(ele.string)
                elif local == "fldSimple":
                    instructions.append(ele.get("w:instr") or ele.get("instr") or "")
            if not any(_PAGE_FIELD_PATTERN.search(text) for text in instructions):
                continue
            for ele in paragraph.descendants:
                if DocxAccessor._w_name(ele) != "t":
                    continue
                value = ele.string
                if isinstance(value, str) and _PAGE_FURNITURE_PATTERN.fullmatch(value.strip()):
                    skip.add(id(ele))
        return skip

    def _local_name(self, tag: Tag) -> str:
        return tag.name.split(":")[-1] if tag.name else ""

    def _find_texts(self, run: Tag):
        # 只取 run 的直接子级文本节点，避免误把文本框、图形等嵌套结构里的
        # <w:t> 当作普通文字搬移或抽取
        return [
            child for child in run.children if self._is_tag_of(child, "t")
        ]

    def _text_values(self, run: Tag):
        # 按文档顺序返回 run 全部直接子级 <w:t> 的文字，空 <w:t/> 记为 ""。
        # 合并时必须按顺序处理全部文本节点，否则同一 run 内的多段文字会被丢弃。
        values = []
        for text in self._find_texts(run):
            value = text.string
            values.append("" if value is None else value)
        return values

    def _last_non_empty_text(self, run: Tag):
        # 取 run 里最后一个真正承载文字的 <w:t>，跳过尾部/中间的空 <w:t/>
        for text in reversed(self._find_texts(run)):
            if text.string is not None and text.string != "":
                return text
        return None

    def _first_non_empty_text(self, run: Tag):
        # 取 run 里第一个真正承载文字的 <w:t>，合并时把前面的文字接到它上面，
        # 才能保证文字顺序不被打乱
        for text in self._find_texts(run):
            if text.string is not None and text.string != "":
                return text
        return None

    def _get_style(self, run: Tag):
        # 与 _is_tag_of 保持同一套策略：按本地名（去前缀）查找 rPr，
        # 否则 <x:r><x:rPr/></x:r> 这类非 w 前缀的 run 取不到格式，
        # 会被误判成与粗体 run 格式相同而在合并时被搬走文字。
        rpr = None
        for child in run.children:
            if self._is_tag_of(child, "rPr"):
                rpr = child
                break
        if rpr is None:
            return {}
        return {
            self._local_name(tag): tag.attrs for tag in rpr.find_all(recursive=False)
        }

    def _text_prefix(self, run: Tag) -> str:
        # 取 run 内文本节点的命名空间前缀（w:t -> "w"），用于判断两段文字
        # 是否属于同一命名空间，跨前缀搬移文字会让读取端丢失条目
        for text in self._find_texts(run):
            return text.prefix or ""
        return ""

    def _is_tag_of(self, ele: PageElement, tag_name: str):
        return (
            isinstance(ele, Tag)
            and self._local_name(ele) == tag_name.split(":")[-1]
        )

    def _is_empty_string(self, ele: PageElement):
        return isinstance(ele, NavigableString) and ele.strip() == ""

    def _get_run_text(self, run: Tag) -> str:
        return "".join(text.get_text() for text in self._find_texts(run))

    def _flatten_run_texts(self, run: Tag, prefix: str):
        # 把 run 的直接子级 <w:t> 全部拍平到一个承接节点上：prefix 拼在第一个
        # 非空 <w:t> 之前，其余 <w:t> 的文字按文档顺序追加，原节点逐个 extract。
        # 只处理 _find_texts 返回的直接子级 <w:t>，其他子元素保持原位。
        texts = self._find_texts(run)
        anchor = self._first_non_empty_text(run)
        if anchor is None:
            return None
        if any(text.get("xml:space") == "preserve" for text in texts):
            anchor["xml:space"] = "preserve"
        merged = prefix + "".join(
            "" if text.string is None else text.string for text in texts
        )
        for text in texts:
            if text is not anchor:
                text.extract()
        anchor.string = merged
        return anchor

    def _boundary_joins_word(self, prev_text: str, next_text: str) -> bool:
        # 仅处理 ASCII 单词内部的分割，避免把没有空格的汉字/假名等连成一条
        if not prev_text or not next_text:
            return False
        return prev_text[-1] in self._WORD_JOIN_CHARS and next_text[0] in self._WORD_JOIN_CHARS

    def _has_special_content(self, run: Tag) -> bool:
        return any(
            self._local_name(tag) in self._NON_TEXT_TAGS
            for tag in run.find_all(True)
        )

    def _text_can_move_out(self, run: Tag) -> bool:
        # 只有当换行、制表符、连字符等非文本内容全部位于文字之前，且 run 的子节点
        # 结构完全可识别时，才能安全地把文字挪到下一个 run，否则会改变顺序或丢内容。
        # 遇到未知或嵌套内容时保守地返回 False（不合并）。
        seen_text = False
        for child in run.children:
            if isinstance(child, NavigableString):
                if child.strip():
                    return False
                continue
            if not isinstance(child, Tag):
                continue
            name = self._local_name(child)
            if name == "rPr":
                continue
            if name == "t":
                # 文本节点应直接挂在 run 下；带嵌套结构视为未知
                if child.find(True) is not None:
                    return False
                seen_text = True
            elif name in self._NON_TEXT_TAGS:
                if seen_text:
                    return False
            else:
                # 未知的非文本子节点，保守地不搬移文字
                return False
        return True

    def _run_has_unknown_content(self, run: Tag) -> bool:
        # 保守判断 run 是否含有无法识别的结构（嵌套文本、未知子节点、裸文本）。
        # 命中时一律不参与合并，避免搬移或丢弃内容。
        for child in run.children:
            if isinstance(child, NavigableString):
                if child.strip():
                    return True
                continue
            if not isinstance(child, Tag):
                continue
            name = self._local_name(child)
            if name == "rPr":
                continue
            if name == "t":
                if child.find(True) is not None:
                    return True
                continue
            if name in self._NON_TEXT_TAGS:
                continue
            return True
        return False

    def _merge_adjacent_same_style_run(self, paragraph: Tag):

        # 排除掉语法检测和空字符串
        child_nodes = [
            ele for ele in paragraph.children
            if not self._is_tag_of(ele, "proofErr") and not self._is_empty_string(ele)
        ]
        new_children = []
        i = 0
        n = len(child_nodes)

        while i < n:
            current = child_nodes[i]

            # 如果不是run节点，直接保留
            if not self._is_tag_of(current, "r"):
                new_children.append(current)
                i += 1
                continue
            # 如果是 run 节点，但是没有文本内容也直接保留
            elif not (current_texts := self._find_texts(current)) or current_texts[0].string is None:
                new_children.append(current)
                i += 1
                continue
            # run 含有无法识别的结构时保守地不合并
            elif self._run_has_unknown_content(current):
                new_children.append(current)
                i += 1
                continue

            # 如果是run节点，尝试合并后续格式相同、或属于同一个单词的run
            merged_run = current
            j = i + 1
            while j < n:
                next_node = child_nodes[j]

                # 遇到其他类型节点，停止合并
                if not self._is_tag_of(next_node, "r"):
                    break
                # 带有换行、制表符、图片、脚注等非纯文本内容，或含有无法识别的结构时，
                # 不参与合并，避免丢失或错误搬移内容
                if self._has_special_content(next_node) or self._run_has_unknown_content(
                    next_node
                ):
                    break
                # 允许尾部/中间的空 <w:t/>，取最后一个非空 <w:t> 作为承接节点；
                # 没有任何非空文字时保持不合并
                next_t = self._last_non_empty_text(next_node)
                if next_t is None:
                    break

                # 文本节点前缀不同（例如粗体 <w:t> 与 <x:t>）时，搬移文字会让只收集
                # 一种前缀的读取端丢掉这条翻译，因此保守地停止合并
                if self._text_prefix(merged_run) != self._text_prefix(next_node):
                    break

                # 换行、制表符等非文本内容位于文字之后时，继续合并会打乱顺序，停止
                if self._has_special_content(merged_run) and not self._text_can_move_out(
                    merged_run
                ):
                    break
                same_style = self._get_style(merged_run) == self._get_style(next_node)
                # 格式不同，但分界点落在单词内部（例如首字母单独加粗）时也要合并，
                # 否则同一个单词会被拆成多个待翻译条目
                if not same_style and not self._boundary_joins_word(
                    self._get_run_text(merged_run), self._get_run_text(next_node)
                ):
                    break

                if not same_style and len(self._get_run_text(next_node)) > len(
                    self._get_run_text(merged_run)
                ):
                    if not self._has_special_content(merged_run) or self._text_can_move_out(
                        merged_run
                    ):
                        # 合并后沿用文字更多的那一段的格式：把当前文字并入下一个 run，
                        # 当前 run 里若只有换行、制表符等非文本内容则原地保留
                        # next_node 含多个 <w:t> 时必须全部按顺序拍平到一个节点上，
                        # 否则同一 run 内的文字会被打散成多条条目（例如 Th / is）
                        prefix = self._get_run_text(merged_run)
                        keep_space = any(
                            text.get("xml:space") == "preserve"
                            for text in self._find_texts(merged_run)
                        )
                        if self._first_non_empty_text(next_node) is None:
                            break
                        for text in self._find_texts(merged_run):
                            text.extract()
                        next_first_t = self._flatten_run_texts(next_node, prefix)
                        if next_first_t is None:
                            break
                        if keep_space:
                            next_first_t["xml:space"] = "preserve"
                        # 换行、制表符等非文本内容留在原来的 run 中，不能丢
                        if self._has_special_content(merged_run):
                            new_children.append(merged_run)
                        merged_run = next_node
                        j += 1
                        continue

                # 跳过尾部的空 <w:t/>，否则 current_t.string 为 None 时拼接会抛 TypeError
                current_t = self._last_non_empty_text(merged_run)
                # merged_run 里没有可承接文字的 <w:t> 时不合并，保住原文
                if current_t is None:
                    break
                # 按文档顺序拼接 next_node 的全部 <w:t>，只取最后一个会把前面的
                # 非空文字（例如 <w:t>c</w:t><w:t>d</w:t> 里的 c）丢掉
                next_text = "".join(self._text_values(next_node))
                if not next_text:
                    break
                if any(
                    text.get("xml:space") == "preserve"
                    for text in self._find_texts(next_node)
                ):
                    current_t["xml:space"] = "preserve"
                current_t.string += next_text
                j += 1
            new_children.append(merged_run)
            i = j  # 跳过已处理的节点

        # 用重构后的子节点列表替换原始内容
        paragraph.clear()
        for node in new_children:
            paragraph.append(node)
