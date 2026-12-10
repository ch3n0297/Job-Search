"""公版履歷 Markdown：解析成有穩定 id 的結構、輸出、照 id 取代。"""

from jobapply.models import Bullet, Item, Resume, Section


def parse(md: str) -> Resume:
    name = ""
    contact: list[str] = []
    sections: list[Section] = []
    item: Item | None = None
    in_bullet = False

    for raw in md.splitlines():
        line = raw.strip()
        if not line:
            in_bullet = False
            continue
        if in_bullet and raw[0] in " \t" and item is not None:
            last = item.bullets[-1]
            last.text = f"{last.text} {line}"
            continue
        in_bullet = False

        if line.startswith("# ") and not name and not sections:
            name = line[2:].strip()
        elif line.startswith("## "):
            sections.append(Section(id=f"s{len(sections) + 1}", title=line[3:].strip()))
            item = None
        elif not sections:
            contact.append(line)
        elif line.startswith("### "):
            item = _new_item(sections[-1], line[4:].strip())
        elif line.startswith("- "):
            if item is None:
                item = _new_item(sections[-1], "")
            item.bullets.append(
                Bullet(id=f"{item.id}.b{len(item.bullets) + 1}", text=line[2:].strip())
            )
            in_bullet = True
        elif item is None:
            sections[-1].lines.append(line)
        else:
            if item.bullets:
                # 一般行在 bullet 之後：開新 Item，保持「一般行在前、bullet 在後」
                item = _new_item(sections[-1], "")
            item.lines.append(line)

    return Resume(name=name, contact=contact, sections=sections)


def _new_item(section: Section, heading: str) -> Item:
    item = Item(id=f"{section.id}.i{len(section.items) + 1}", heading=heading)
    section.items.append(item)
    return item


def render(resume: Resume) -> str:
    blocks: list[str] = []
    if resume.name:
        blocks.append(f"# {resume.name}")
    if resume.contact:
        blocks.append("\n".join(resume.contact))
    for section in resume.sections:
        blocks.append(f"## {section.title}")
        blocks.extend(line for line in section.lines if line)
        for item in section.items:
            blocks.extend(_render_item(item))
    return "\n\n".join(blocks) + "\n"


def _render_item(item: Item) -> list[str]:
    lines = [line for line in item.lines if line]
    bullets = ["\n".join(f"- {b.text}" for b in item.bullets)] if item.bullets else []
    heading = [f"### {item.heading}"] if item.heading else []
    return [*heading, *lines, *bullets]


def has_content(section: Section) -> bool:
    """區段有非空的一般行，或有項目帶標題、非空一般行、bullet。"""
    return any(section.lines) or any(
        item.heading or any(item.lines) or item.bullets for item in section.items
    )


def targets(resume: Resume) -> dict[str, str]:
    result: dict[str, str] = {}
    for section in resume.sections:
        result.update(_line_targets(section.id, section.lines))
        for item in section.items:
            result.update(_line_targets(item.id, item.lines))
            result.update({b.id: b.text for b in item.bullets})
    return result


def _line_targets(owner_id: str, lines: list[str]) -> dict[str, str]:
    return {f"{owner_id}.l{n}": line for n, line in enumerate(lines, 1) if line}


def replace(resume: Resume, target_id: str, text: str | None) -> Resume:
    if target_id not in targets(resume):
        raise KeyError(target_id)
    new = resume.model_copy(deep=True)
    for section in new.sections:
        _replace_line(section.id, section.lines, target_id, text)
        for item in section.items:
            _replace_line(item.id, item.lines, target_id, text)
            _replace_bullet(item, target_id, text)
    return new


def _replace_line(owner_id: str, lines: list[str], target_id: str, text: str | None) -> None:
    for n in range(len(lines)):
        if f"{owner_id}.l{n + 1}" == target_id:
            # 拿掉時留空字串占位，讓其他行的 id 不重排
            lines[n] = "" if text is None else text


def _replace_bullet(item: Item, target_id: str, text: str | None) -> None:
    for bullet in list(item.bullets):
        if bullet.id == target_id:
            if text is None:
                item.bullets.remove(bullet)
            else:
                bullet.text = text


def facts_text(md: str) -> str:
    """同 plain_text，但不含姓名與聯絡資訊。"""
    resume = parse(md).model_copy(update={"name": "", "contact": []})
    return plain_text(render(resume))


def plain_text(md: str) -> str:
    lines = []
    for raw in md.splitlines():
        line = raw.strip()
        if line.startswith("#"):
            line = line.lstrip("#").strip()
        elif line.startswith("- "):
            line = line[2:].strip()
        if line:
            lines.append(line)
    return "\n".join(lines)
