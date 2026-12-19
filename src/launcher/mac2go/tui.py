"""基于 curses 的极简中文 TUI 组件。

运行在 foot 终端（Wayland）里，支持 UTF-8 宽字符。所有绘制都做边界裁剪，
终端很小也不会抛异常。
"""

from __future__ import annotations

import curses
import locale
import unicodedata

# 颜色对编号
C_NORMAL = 0
C_ACCENT = 1
C_OK = 2
C_WARN = 3
C_ERR = 4
C_DIM = 5
C_SEL = 6
C_REV = 7


def disp_width(s: str) -> int:
    w = 0
    for ch in s:
        if unicodedata.combining(ch):
            continue
        w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return w


def truncate(s: str, maxw: int) -> str:
    if maxw <= 0:
        return ""
    if disp_width(s) <= maxw:
        return s
    out = []
    w = 0
    for ch in s:
        cw = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        if w + cw > maxw:
            break
        out.append(ch)
        w += cw
    return "".join(out)


def wrap(s: str, maxw: int) -> list[str]:
    """按显示宽度折行（不拆英文单词，简单按字符折）。"""
    if maxw <= 0:
        return [s]
    lines: list[str] = []
    for raw in s.split("\n"):
        if raw == "":
            lines.append("")
            continue
        cur, w = [], 0
        for ch in raw:
            cw = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
            if w + cw > maxw and cur:
                lines.append("".join(cur))
                cur, w = [], 0
            cur.append(ch)
            w += cw
        lines.append("".join(cur))
    return lines


class UI:
    def __init__(self, stdscr) -> None:
        self.scr = stdscr
        try:
            locale.setlocale(locale.LC_ALL, "")
        except locale.Error:
            pass
        self.has_color = False
        try:
            curses.start_color()
            curses.use_default_colors()
            curses.init_pair(C_ACCENT, curses.COLOR_CYAN, -1)
            curses.init_pair(C_OK, curses.COLOR_GREEN, -1)
            curses.init_pair(C_WARN, curses.COLOR_YELLOW, -1)
            curses.init_pair(C_ERR, curses.COLOR_RED, -1)
            curses.init_pair(C_DIM, curses.COLOR_WHITE, -1)
            curses.init_pair(C_SEL, curses.COLOR_BLACK, curses.COLOR_CYAN)
            curses.init_pair(C_REV, curses.COLOR_BLACK, curses.COLOR_WHITE)
            self.has_color = True
        except curses.error:
            self.has_color = False
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        self.scr.keypad(True)
        self.scr.timeout(-1)

    # ---- 基础绘制 ----
    def color(self, pair: int, extra: int = 0) -> int:
        if not self.has_color:
            return extra | (curses.A_REVERSE if pair == C_SEL else 0)
        return curses.color_pair(pair) | extra

    def size(self) -> tuple[int, int]:
        try:
            return self.scr.getmaxyx()
        except curses.error:
            return (24, 80)

    def clear(self) -> None:
        try:
            self.scr.erase()
        except curses.error:
            pass

    def put(self, y: int, x: int, text: str, attr: int = 0) -> None:
        h, w = self.size()
        if y < 0 or y >= h or x >= w or not text:
            return
        if x < 0:
            # 左裁剪：简单丢弃左侧字符
            skip = -x
            text = text[skip:]
            x = 0
        text = truncate(text, w - x)
        if not text:
            return
        try:
            self.scr.addstr(y, x, text, attr)
        except curses.error:
            pass

    def center(self, y: int, text: str, attr: int = 0) -> None:
        h, w = self.size()
        if y < 0 or y >= h:
            return
        text = truncate(text, max(0, w - 2))
        x = max(0, (w - disp_width(text)) // 2)
        self.put(y, x, text, attr)

    def fill(self, y: int, attr: int = 0) -> None:
        h, w = self.size()
        if 0 <= y < h:
            self.put(y, 0, " " * w, attr)

    def refresh(self) -> None:
        try:
            self.scr.refresh()
        except curses.error:
            pass

    # ---- 布局 ----
    def _header(self, step: str, title: str) -> int:
        h, w = self.size()
        self.clear()
        self.fill(0, self.color(C_ACCENT, curses.A_BOLD))
        left = " Mac2Go "
        self.put(0, 0, left, self.color(C_ACCENT, curses.A_BOLD))
        if step:
            self.put(0, len(left), f" {step} ", self.color(C_ACCENT, curses.A_BOLD))
        mid = f"· {title}"
        self.put(0, len(left) + len(step) + 3, mid, self.color(C_ACCENT, curses.A_BOLD))
        for x in range(0, w):
            pass
        return 2

    def _footer(self, hints: str) -> int:
        h, w = self.size()
        if h < 2:
            return h - 1
        self.fill(h - 1, self.color(C_REV))
        self.put(h - 1, 1, truncate(hints, w - 2), self.color(C_REV))
        return h - 2

    # ---- 页面 ----
    def message(self, step: str, title: str, lines: list[str], *,
                hints: str = "按任意键继续", tone: int = C_NORMAL,
                wait: bool = True, timeout_ms: int | None = None) -> str | int | None:
        """显示一页文字。返回按键（无按键超时返回 None）。"""
        y = self._header(step, title)
        bottom = self._footer(hints) if hints else self.size()[0] - 1
        h, w = self.size()
        maxw = max(10, w - 6)
        row = y + 1
        for i, line in enumerate(lines):
            attr = self.color(tone) if i == 0 else 0
            for part in wrap(line, maxw):
                if row >= bottom:
                    break
                self.put(row, 3, part, attr)
                row += 1
            if row >= bottom:
                break
        self.refresh()
        if not wait:
            return None
        return self.wait_key(timeout_ms)

    def info_page(self, step: str, title: str, lines: list[tuple[str, int]], *,
                  hints: str = "按任意键继续", wait: bool = True,
                  timeout_ms: int | None = None) -> str | int | None:
        """带分段颜色的信息页。lines 为 [(文本, 颜色对), ...]，空文本换行。"""
        y = self._header(step, title)
        bottom = self._footer(hints) if hints else self.size()[0] - 1
        h, w = self.size()
        maxw = max(10, w - 6)
        row = y + 1
        for text, pair in lines:
            attr = self.color(pair)
            if text == "":
                row += 1
                continue
            for part in wrap(text, maxw):
                if row >= bottom:
                    break
                self.put(row, 3, part, attr)
                row += 1
            if row >= bottom:
                break
        self.refresh()
        if not wait:
            return None
        return self.wait_key(timeout_ms)

    def wait_key(self, timeout_ms: int | None = None) -> str | int | None:
        self.scr.timeout(timeout_ms if timeout_ms is not None else -1)
        try:
            while True:
                try:
                    ch = self.scr.get_wch()
                except curses.error:
                    return None
                if ch == curses.KEY_RESIZE:
                    self.refresh()
                    continue
                return ch
        finally:
            self.scr.timeout(-1)

    def menu(self, step: str, title: str, items: list[dict], *,
             hints: str, selected: int = 0, context: list[tuple[str, int]] | None = None
             ) -> tuple[str, int | str]:
        """可滚动的选择菜单。

        items: [{"label": str, "sub": str, "tag": str, "disabled": bool}]
        返回 ("select", 下标) 或 ("key", 字符/键码)。
        """
        if not items:
            selected = 0
        selected = max(0, min(selected, len(items) - 1))
        top = 0
        while True:
            h, w = self.size()
            y = self._header(step, title)
            bottom = self._footer(hints)
            row = y + 1
            if context:
                for text, pair in context:
                    if row >= bottom:
                        break
                    self.put(row, 3, truncate(text, max(8, w - 6)), self.color(pair))
                    row += 1
                row += 1
            list_top = row
            list_h = max(1, bottom - list_top)
            if selected < top:
                top = selected
            if selected >= top + list_h:
                top = selected - list_h + 1
            visible = items[top:top + list_h]
            for i, item in enumerate(visible):
                idx = top + i
                is_sel = idx == selected
                label = item.get("label", "")
                tag = item.get("tag", "")
                sub = item.get("sub", "")
                disabled = item.get("disabled", False)
                prefix = "▶ " if is_sel else "  "
                line = f"{prefix}{label}"
                if tag:
                    line += f"   {tag}"
                if sub:
                    line += f"  {sub}"
                if is_sel:
                    self.fill(list_top + i, self.color(C_SEL))
                    self.put(list_top + i, 0, " " * w, self.color(C_SEL))
                    self.put(list_top + i, 2, truncate(line, w - 4), self.color(C_SEL, curses.A_BOLD))
                else:
                    attr = self.color(C_DIM) if disabled else 0
                    self.put(list_top + i, 2, truncate(line, w - 4), attr)
            if len(items) > list_h:
                info = f"  {selected + 1}/{len(items)}"
                self.put(bottom, max(0, w - len(info) - 1), info, self.color(C_DIM))
            self.refresh()
            ch = self.wait_key(120)
            if ch is None:
                continue
            if ch in (curses.KEY_UP, "k"):
                selected = (selected - 1) % len(items)
            elif ch in (curses.KEY_DOWN, "j"):
                selected = (selected + 1) % len(items)
            elif ch == curses.KEY_PPAGE:
                selected = max(0, selected - list_h)
            elif ch == curses.KEY_NPAGE:
                selected = min(len(items) - 1, selected + list_h)
            elif ch in ("\n", "\r", curses.KEY_ENTER):
                if not items[selected].get("disabled", False):
                    return ("select", selected)
            elif ch == curses.KEY_RESIZE:
                continue
            else:
                if isinstance(ch, str) and len(ch) == 1 and ord(ch) < 32:
                    continue
                return ("key", ch)

    def input(self, step: str, title: str, label: str, *,
              initial: str = "", masked: bool = False,
              hints: str = "Enter 确认   Esc 取消",
              allow_empty: bool = False,
              note: str = "") -> str | None:
        """单行输入。返回字符串；Esc 返回 None。"""
        buf = list(initial)
        show = False
        while True:
            h, w = self.size()
            y = self._header(step, title)
            bottom = self._footer(hints)
            row = y + 2
            if note:
                for part in wrap(note, max(10, w - 8)):
                    self.put(row, 3, part, self.color(C_DIM))
                    row += 1
                row += 1
            self.put(row, 3, label, self.color(C_ACCENT, curses.A_BOLD))
            row += 1
            field_w = max(10, min(w - 8, 60))
            raw = "".join(buf)
            shown = raw if (show or not masked) else "●" * len(raw)
            # 字段框
            self.put(row, 3, "┌" + "─" * field_w + "┐", self.color(C_DIM))
            self.put(row + 1, 3, "│", self.color(C_DIM))
            self.put(row + 1, 5, truncate(shown, field_w - 2), 0)
            self.put(row + 1, 3 + field_w + 1, "│", self.color(C_DIM))
            self.put(row + 2, 3, "└" + "─" * field_w + "┘", self.color(C_DIM))
            # 光标
            caret = 5 + disp_width(truncate(shown, field_w - 2))
            try:
                self.scr.move(row + 1, min(w - 2, caret))
                curses.curs_set(1)
            except curses.error:
                pass
            if masked:
                extra = "（Tab 显示/隐藏）"
                self.put(row + 4, 3, extra, self.color(C_DIM))
            self.refresh()
            ch = self.wait_key(-1)
            if ch is None:
                continue
            if ch == "\n" or ch == "\r" or ch == curses.KEY_ENTER:
                val = "".join(buf)
                if not val and not allow_empty:
                    continue
                try:
                    curses.curs_set(0)
                except curses.error:
                    pass
                return val
            if ch == "\x1b":
                try:
                    curses.curs_set(0)
                except curses.error:
                    pass
                return None
            if ch in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                if buf:
                    buf.pop()
            elif ch == "\t" and masked:
                show = not show
            elif isinstance(ch, str) and ch.isprintable():
                if disp_width("".join(buf) + ch) < field_w - 2:
                    buf.append(ch)
            self.scr.nodelay(False)

    def busy(self, step: str, title: str, message: str, spinner: str = "◐") -> None:
        self.message(step, title, [f"{spinner} {message}"], hints="请稍候…", wait=False)
