import logging
import time


logger = logging.getLogger("AiNiee.translation")


class PreparationCancelled(Exception):
    """Stop before publishing a partially filtered project."""


class StageProgress:
    def __init__(self, name, total, is_cancelled=None):
        self.name = name
        self.total = total
        self.done = 0
        self.is_cancelled = is_cancelled
        self.started = self.last = time.monotonic()
        self.check()
        logger.info("[预处理] %s：0/%d", name, total)

    def check(self):
        if self.is_cancelled and self.is_cancelled():
            logger.info("[预处理] 已停止%s：%d/%d", self.name, self.done, self.total)
            raise PreparationCancelled

    def advance(self, count):
        self.done += count
        self.check()
        now = time.monotonic()
        if self.done == self.total:
            logger.info("[预处理] %s完成：%d/%d，耗时 %.1f 秒",
                        self.name, self.done, self.total, now - self.started)
        elif now - self.last >= 2 and self.done:
            self.last = now
            seconds = round((now - self.started) * (self.total - self.done) / self.done)
            logger.info("[预处理] %s：%d/%d (%.1f%%)，本阶段预计剩余 %d:%02d",
                        self.name, self.done, self.total, self.done * 100 / self.total,
                        seconds // 60, seconds % 60)

    def track(self, items):
        pending = 0
        for item in items:
            yield item
            pending += 1
            if pending == 256:
                self.advance(pending)
                pending = 0
        if pending:
            self.advance(pending)
