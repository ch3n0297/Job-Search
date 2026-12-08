"""預設的職缺看板清單與清單文字的解析。"""

DEFAULT_BOARDS: list[tuple[str, str]] = [
    ("ashby", "baseten"),
    ("ashby", "replit"),
    ("ashby", "modal"),
    ("ashby", "pylon"),
    ("ashby", "suno"),
    ("ashby", "decagon"),
    ("ashby", "cognition"),
    ("ashby", "mintlify"),
    ("ashby", "watershed"),
    ("greenhouse", "nuro"),
    ("greenhouse", "checkr"),
    ("greenhouse", "mercury"),
    ("greenhouse", "vercel"),
    ("greenhouse", "faire"),
    ("greenhouse", "discord"),
    ("lever", "wealthfront"),
    ("lever", "zoox"),
]


def parse_boards(text: str) -> list[tuple[str, str]]:
    boards: list[tuple[str, str]] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        source, sep, board = line.partition(":")
        source, board = source.strip(), board.strip()
        if not sep or not source or not board:
            raise ValueError(f"第 {number} 行格式不對（要 來源:代號）：{raw!r}")
        boards.append((source, board))
    return boards
