"""What `desk filings inspect` shows: what the parser made of each file, and what to check.

The parser marks deleted words by the styles it knows. A filing can use others, such as red text
without a line through it, so this lists every inline style it doesn't know.
"""

from collections.abc import Callable, Iterable
from pathlib import Path

from loan_desk.demo import printable
from loan_desk.filings.outline import outline
from loan_desk.filings.parsing import ParsedFiling, UnknownStyle, UnreadableFiling, parse_filing

Say = Callable[[str], None]


def find_files(paths: Iterable[Path]) -> list[Path]:
    """The files themselves, and the .htm and .html files directly inside the folders."""
    files: list[Path] = []
    for path in paths:
        if path.is_dir():
            files += sorted(f for f in path.iterdir() if f.suffix.lower() in {".htm", ".html"})
        else:
            files.append(path)
    return files


def inspect_files(files: Iterable[Path], say: Say) -> bool:
    """True if every file could be read."""
    all_read = True
    for file in files:
        say(printable(file))
        try:
            filing = parse_filing(file.read_bytes())
        except UnreadableFiling as error:
            say(f"  Can't be read: {error}.")
            all_read = False
        else:
            _show(filing, say)
        say("")
    return all_read


def _show(filing: ParsedFiling, say: Say) -> None:
    runs = [run for block in filing.blocks for run in block.runs]
    marks = [run.mark for run in runs]
    say(f"  Sections {len(outline(filing.blocks))}, blocks {len(filing.blocks)}")
    say(f"  Deleted passages {marks.count('deleted')}, inserted {marks.count('inserted')}")
    if not filing.unknown_styles:
        say("  Every inline style is one the parser knows.")
        return
    say("  Inline styles the parser doesn't know, and how it marked the text that has them:")
    for style in filing.unknown_styles:
        say(f"    {_line(style)}")


def _line(style: UnknownStyle) -> str:
    counts = ", ".join(f"{count} {mark}" for mark, count in sorted(style.counts.items()))
    line = f"{sum(style.counts.values()):>5}  {printable(style.style)[:60]}  ({counts})"
    sample = printable(style.sample)
    return f"{line}  {sample!r}" if sample else line
