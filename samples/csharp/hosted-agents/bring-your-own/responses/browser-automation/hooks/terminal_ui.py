from contextlib import contextmanager
import os
import select
import shutil
import sys
import time


def clean_label(value):
    return "".join(char if char.isprintable() else " " for char in str(value))


def is_interactive():
    if os.environ.get("AZD_NO_PROMPT", "").lower() in ("1", "t", "true", "yes"):
        return False
    mode = os.environ.get("AZD_NON_INTERACTIVE", "").lower()
    unattended = mode == "true" or (mode != "false" and bool(os.environ.get("CI")))
    return (not unattended and sys.stdin.isatty() and sys.stderr.isatty()
            and os.environ.get("TERM") != "dumb")


@contextmanager
def loading(message):
    transient = sys.stderr.isatty() and os.environ.get("TERM") != "dumb"
    if transient:
        width = max(1, shutil.get_terminal_size().columns - 1)
        print(clean_label(message)[:width], end="", file=sys.stderr, flush=True)
    else:
        print(clean_label(message), file=sys.stderr, flush=True)
    try:
        yield
    finally:
        if transient:
            sys.stderr.write("\r\x1b[2K")
            sys.stderr.flush()


def read_key(timeout):
    if os.name == "nt":
        import msvcrt

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if msvcrt.kbhit():
                key = msvcrt.getwch()
                if key in ("\x00", "\xe0"):
                    return {"H": "up", "P": "down"}.get(msvcrt.getwch(), "")
                return {"\r": "enter", "\x1b": "escape", "\x03": "cancel", "\x08": "backspace"}.get(key, key)
            time.sleep(0.05)
        return "timeout"
    if not select.select([sys.stdin], [], [], timeout)[0]:
        return "timeout"
    raw = os.read(sys.stdin.fileno(), 1)
    if raw and raw[0] >= 0xC2:
        length = 2 if raw[0] < 0xE0 else 3 if raw[0] < 0xF0 else 4
        for _ in range(length - 1):
            if not select.select([sys.stdin], [], [], 0.05)[0]:
                break
            raw += os.read(sys.stdin.fileno(), 1)
    key = raw.decode("utf-8", errors="ignore")
    if key == "\x1b" and select.select([sys.stdin], [], [], 0.05)[0]:
        sequence = os.read(sys.stdin.fileno(), 1).decode("ascii", errors="ignore")
        if sequence == "[":
            if select.select([sys.stdin], [], [], 0.05)[0]:
                direction = os.read(sys.stdin.fileno(), 1).decode("ascii", errors="ignore")
                return {"A": "up", "B": "down"}.get(direction, "")
            return ""
    return {"\r": "enter", "\n": "enter", "\x1b": "escape", "\x03": "cancel",
            "\x08": "backspace", "\x7f": "backspace"}.get(key, key)


def highlight(text, color):
    return f"\x1b[94m{text}\x1b[0m" if color else text


def choice_lines(prompt, labels, matches, index, query, searchable, hint, width, page_size, color):
    lines = [f"? {prompt}"[:width], ""]
    if searchable:
        count = f"{len(matches)} of {len(labels)} matches" if query else f"{len(labels)} available"
        lines += [f"  Filter: {query or 'Type to filter list'} | {count}"[:width], ""]
    start = max(0, min(index - page_size // 2, len(matches) - page_size))
    visible = matches[start:start + page_size]
    if start:
        lines.append("  ...")
    for offset, original in enumerate(visible):
        number = f"{original + 1}. " if searchable else ""
        marker = "> " if start + offset == index else "  "
        row = f"  {marker}{number}{labels[original]}"[:width]
        lines.append(highlight(row, color) if start + offset == index else row)
    if not matches:
        lines.append("  No matches. Edit the filter to continue."[:width])
    if start + len(visible) < len(matches):
        lines.append("  ...")
    lines += [
        "",
        "-" * min(50, width),
        "Use arrows to move, type ? for hint"[:width],
    ]
    if hint:
        lines += [
            "Enter: select | Esc: cancel | Ctrl+C: quit"[:width],
            ("Type: filter by name/ID | Backspace: edit" if searchable else
             "The highlighted option is selected with Enter.")[:width],
        ]
    return lines


def choose(prompt, labels, required=True, searchable=False):
    return _select(prompt, labels, required=required, searchable=searchable)


def confirm(prompt):
    return bool(_select(prompt, ["No", "Yes"], required=False, confirmation=True))


def _select(prompt, labels, required=True, searchable=False, confirmation=False):
    if not labels:
        raise ValueError("A selector requires at least one option.")
    if not is_interactive():
        if required:
            raise RuntimeError(f"A selection is required for '{prompt}' in noninteractive mode. "
                               "Configure it explicitly before running.")
        return 0
    labels = [clean_label(label) for label in labels]
    index = 0
    query = ""
    answer = ""
    hint = False
    line_count = 0
    cursor_offset = 0
    terminal_state = None
    selected = None
    color = sys.stderr.isatty() and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"

    def draw(lines, inline=False):
        nonlocal line_count, cursor_offset
        if cursor_offset:
            sys.stderr.write(f"\r\x1b[{cursor_offset}B")
            cursor_offset = 0
        if line_count:
            sys.stderr.write(f"\x1b[{line_count}A")
        height = max(line_count, len(lines))
        for offset in range(height):
            line = lines[offset] if offset < len(lines) else ""
            sys.stderr.write("\r\x1b[2K" + line + "\n")
        if height > len(lines):
            sys.stderr.write(f"\x1b[{height - len(lines)}A")
        line_count = len(lines)
        if inline and lines:
            cursor_offset = len(lines)
            sys.stderr.write(f"\x1b[{cursor_offset}A\r\x1b[{len(lines[0])}C")
        sys.stderr.flush()

    if os.name != "nt":
        import termios
        import tty

        terminal_state = termios.tcgetattr(sys.stdin.fileno())
        tty.setcbreak(sys.stdin.fileno())
    try:
        while True:
            matches = [i for i, label in enumerate(labels) if query.casefold() in label.casefold()]
            size = shutil.get_terminal_size()
            width = max(20, size.columns - 1)
            page_size = min(7, len(labels), max(1, size.lines - (14 if searchable else 12)))
            if confirmation:
                lines = [f"{prompt} [type ? for hint] [Y/n] {answer}"[:width]]
                if hint:
                    lines.append("Type yes or no, then Enter. Enter alone defaults to Yes."[:width])
                draw(lines, inline=True)
            else:
                draw(choice_lines(prompt, labels, matches, index, query, searchable, hint, width, page_size, color))
            key = read_key(60)
            if confirmation and key == "enter":
                if answer.casefold() in ("", "y", "yes", "n", "no"):
                    selected = int(answer.casefold() in ("", "y", "yes"))
                    return selected
                hint = True
            elif confirmation and key == "backspace":
                answer = answer[:-1]
            elif key == "up" and matches:
                index = (index - 1) % len(matches)
            elif key == "down" and matches:
                index = (index + 1) % len(matches)
            elif key == "enter" and matches:
                selected = matches[index]
                return selected
            elif key == "escape" and not confirmation:
                raise KeyboardInterrupt
            elif key in ("escape", "timeout"):
                if required:
                    raise RuntimeError("A selection is required after opting in; capability configuration cancelled.")
                selected = 0
                return selected
            elif key == "cancel":
                raise KeyboardInterrupt
            elif key == "?":
                hint = not hint
            elif confirmation and len(key) == 1 and key.isprintable():
                answer += key
            elif searchable and key == "backspace":
                query = query[:-1]
                index = 0
            elif searchable and len(key) == 1 and key.isprintable():
                query += key
                index = 0
    finally:
        draw([])
        if selected is not None:
            width = max(20, shutil.get_terminal_size().columns - 1)
            question = (f"{prompt} [type ? for hint] [Y/n] " if confirmation else f"? {prompt} ")
            value = labels[selected][:max(0, width - len(question))]
            summary = question[:width] + highlight(value, color)
            print(summary, file=sys.stderr)
        if terminal_state is not None:
            import termios

            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, terminal_state)
