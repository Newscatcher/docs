#!/usr/bin/env python3
"""Generate llms-full.txt: the full text of every NewsCatcher docs page, as Markdown.

llms.txt is the short index of the Latest docs (scripts/generate_llms_txt.py).
llms-full.txt holds the text itself, for the Latest docs first and then the
Enterprise docs, in the order of the docs.json navigation. A file at the
repository root replaces the one Mintlify generates, which links to the
mintlify.dev domain and covers the Latest docs only.

Each page is written as:

    # <title>
    Source: https://www.newscatcherapi.com/docs/<page>
    Section: <version> > <tab> > <group>

    <description>

    <page text>

MDX components (Card, Steps, Tabs, ParamField, ...) become plain Markdown,
imported snippets are inlined, and links become absolute. Endpoint pages are
written from their OpenAPI spec: method and path, parameters, request body and
responses. An unknown component is an error, so a new one is never copied raw.

The output is deterministic: identical inputs always produce identical output.

Usage:
    python scripts/generate_llms_full_txt.py
    python scripts/generate_llms_full_txt.py --output path/to/llms-full.txt
    python scripts/generate_llms_full_txt.py --check   # exit 1 if file would change

Requirements:
    pip install pyyaml
"""

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from generate_llms_txt import (  # noqa: E402
    BASE_URL,
    DOCS_JSON_PATH,
    OPENAPI_ENDPOINT_RE,
    load_spec,
    parse_frontmatter,
    slugify,
)

OUTPUT_PATH = "llms-full.txt"

HEADER = f"""# NewsCatcher documentation: full text

> Every page of the NewsCatcher docs in one file, as Markdown. The Latest docs come first: the News API (`/search`, `/articles`) and the Agent. The Enterprise docs follow: the Enterprise News API (v3) and the Local News API. These are separate APIs: their endpoints, parameters and authentication differ from the Latest News API, so check the `Section` line of each page. For a short index with links, read {BASE_URL}/llms.txt.

Each page starts with `# <title>`, then `Source:` (the page URL: cite it, not this file) and `Section:` (where the page sits in the docs).
"""

CALLOUTS = {"Note": "Note", "Tip": "Tip", "Warning": "Warning", "Info": "Info", "Check": "Check", "Danger": "Danger"}
UNWRAP = {"CardGroup", "Columns", "CodeGroup", "AccordionGroup", "Tabs", "Frame", "Steps"}
TITLED = {"Tab", "Accordion", "Expandable"}
FIELDS = {"ParamField", "ResponseField"}

_TAG_RE = re.compile(r"<(/?)([A-Z][A-Za-z0-9]*)((?:\s[^<>]*?)?)\s*(/?)>", re.DOTALL)
_ATTR_RE = re.compile(r"""([A-Za-z_:][\w:.-]*)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|\{([^{}]*)\}))?""")
_CODE_TOKEN_RE = re.compile(r"^(.*?)\x00CODE(\d+)\x00[ \t]*$", re.MULTILINE)
_INLINE_TOKEN_RE = re.compile(r"\x01(\d+)\x01")
_IMPORT_RE = re.compile(r"""^import\s+(\w+)\s+from\s+["']([^"']+)["'];?[ \t]*$""", re.MULTILINE)


# ---------------------------------------------------------------------------
# Navigation
# ---------------------------------------------------------------------------


def nav_entries(docs_json: dict) -> list[tuple[str, str, str | None]]:
    """List every navigation entry, Latest version first, in docs.json order.

    Args:
        docs_json (dict): The parsed docs.json.

    Returns:
        list[tuple[str, str, str | None]]: (entry, section, openapi spec path)
        for each page or endpoint, without duplicates.
    """
    found: list[tuple[str, str, str | None]] = []
    seen: set[str] = set()

    def walk(node, crumbs: list[str], spec: str | None) -> None:
        if isinstance(node, str):
            if node not in seen:
                seen.add(node)
                found.append((node, " > ".join(crumbs), spec))
        elif isinstance(node, list):
            for child in node:
                walk(child, crumbs, spec)
        elif isinstance(node, dict):
            label = node.get("version") or node.get("tab") or node.get("group") or node.get("dropdown")
            child_crumbs = crumbs + [label] if label else crumbs
            child_spec = node.get("openapi", spec)
            for key in ("tabs", "dropdowns", "groups", "pages"):
                if key in node:
                    walk(node[key], child_crumbs, child_spec)

    versions = docs_json["navigation"]["versions"]
    versions = sorted(versions, key=lambda v: v.get("version") != "Latest")
    walk(versions, [], None)
    return found


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------


def absolute(url: str) -> str:
    """Make a docs-relative link absolute on the public docs domain.

    Args:
        url (str): A link such as "/news/filters#dates" or "/docs/news/filters".

    Returns:
        str: The absolute URL; other links are returned unchanged.
    """
    if not url.startswith("/") or url.startswith("//"):
        return url
    if url == "/docs" or url.startswith("/docs/") or url.startswith("/docs#"):
        url = url[len("/docs"):]
    return f"{BASE_URL}{url}"


def absolutize_links(text: str) -> str:
    """Make every Markdown and HTML link of a text absolute.

    Args:
        text (str): Markdown, with code already replaced by placeholders.

    Returns:
        str: The text with absolute links.
    """
    text = re.sub(r"\]\((/[^)\s]*)", lambda m: "](" + absolute(m.group(1)), text)
    return re.sub(r"""\b(href|src)=(["'])(/[^"']*)\2""", lambda m: f"{m.group(1)}={m.group(2)}{absolute(m.group(3))}{m.group(2)}", text)


# ---------------------------------------------------------------------------
# MDX to Markdown
# ---------------------------------------------------------------------------


class Element:
    """One MDX component with its attributes and children."""

    def __init__(self, name: str, attrs: dict[str, str]):
        """Create an element.

        Args:
            name (str): Component name, such as "Card".
            attrs (dict[str, str]): Attribute values; a bare attribute is "true".
        """
        self.name = name
        self.attrs = attrs
        self.children: list = []


def parse_attrs(raw: str) -> dict[str, str]:
    """Parse the attributes of an opening tag.

    Args:
        raw (str): The text between the component name and ">".

    Returns:
        dict[str, str]: Attribute values; a bare attribute is "true".
    """
    attrs = {}
    for match in _ATTR_RE.finditer(raw):
        name, dq, sq, expr = match.groups()
        value = dq if dq is not None else sq if sq is not None else expr
        attrs[name] = "true" if value is None else value.strip().strip("\"'")
    return attrs


def protect_code(text: str) -> tuple[str, list[list[str]], list[str]]:
    """Replace fenced code blocks and inline code with placeholders.

    Args:
        text (str): The MDX text.

    Returns:
        tuple: The text, the code blocks (lines without the fence's indent), and
        the inline code spans.
    """
    blocks: list[list[str]] = []
    out: list[str] = []
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.lstrip()
        fence = re.match(r"(`{3,}|~{3,})", stripped)
        if fence:
            indent = line[: len(line) - len(stripped)]
            marker = fence.group(1)
            block = [stripped]
            i += 1
            while i < len(lines):
                inner = lines[i]
                block.append(inner[len(indent):] if inner.startswith(indent) else inner.lstrip())
                if inner.strip().startswith(marker) and inner.strip().strip(marker[0]) == "":
                    break
                i += 1
            blocks.append(block)
            out.append(f"{indent}\x00CODE{len(blocks) - 1}\x00")
        else:
            out.append(line)
        i += 1

    spans: list[str] = []

    def keep(match: re.Match) -> str:
        spans.append(match.group(0))
        return f"\x01{len(spans) - 1}\x01"

    protected = re.sub(r"`[^`\n]+`", keep, "\n".join(out))
    return protected, blocks, spans


def restore_code(text: str, blocks: list[list[str]], spans: list[str]) -> str:
    """Put code blocks and inline code back in place of their placeholders.

    Args:
        text (str): Text with placeholders.
        blocks (list[list[str]]): Code blocks from protect_code.
        spans (list[str]): Inline code spans from protect_code.

    Returns:
        str: The text with its code.
    """
    def block(match: re.Match) -> str:
        prefix = match.group(1)
        return "\n".join((prefix + line).rstrip() if line else prefix.rstrip() for line in blocks[int(match.group(2))])

    text = _CODE_TOKEN_RE.sub(block, text)
    return _INLINE_TOKEN_RE.sub(lambda m: spans[int(m.group(1))], text)


def parse_tree(text: str, where: str, problems: list[str]) -> list:
    """Parse MDX text into text pieces and Elements.

    Args:
        text (str): MDX with code replaced by placeholders.
        where (str): The page, for error messages.
        problems (list[str]): Receives unbalanced tags.

    Returns:
        list: Top-level children (str or Element).
    """
    root = Element("#root", {})
    stack = [root]
    pos = 0
    for match in _TAG_RE.finditer(text):
        stack[-1].children.append(text[pos: match.start()])
        pos = match.end()
        closing, name, raw_attrs, self_closing = match.groups()
        if closing:
            if stack[-1].name != name:
                problems.append(f"{where}: </{name}> closes <{stack[-1].name}>")
                continue
            stack.pop()
        else:
            element = Element(name, parse_attrs(raw_attrs))
            stack[-1].children.append(element)
            if not self_closing:
                stack.append(element)
    stack[-1].children.append(text[pos:])
    if len(stack) > 1:
        problems.append(f"{where}: <{stack[-1].name}> is never closed")
    return root.children


def dedent(text: str) -> str:
    """Remove the common indentation of a component's content.

    The first line is ignored when it follows the opening tag on the same line.

    Args:
        text (str): The raw content.

    Returns:
        str: The content, dedented and stripped of blank edges.
    """
    lines = text.split("\n")
    first, rest = (lines[0].strip(), lines[1:]) if lines and lines[0].strip() else ("", lines[1:] if lines else [])
    widths = [len(line) - len(line.lstrip()) for line in rest if line.strip()]
    cut = min(widths) if widths else 0
    body = [line[cut:] for line in rest]
    return "\n".join(([first] if first else []) + body).strip("\n").strip()


def indent_continuation(text: str, prefix: str) -> str:
    """Indent every line but the first, for content under a list item.

    Args:
        text (str): The text.
        prefix (str): The indentation to add.

    Returns:
        str: The indented text.
    """
    lines = text.split("\n")
    return "\n".join([lines[0]] + [(prefix + line) if line.strip() else "" for line in lines[1:]])


class Converter:
    """Turn the MDX of one page into Markdown."""

    def __init__(self, root: Path, snippets: dict[str, str], where: str, problems: list[str]):
        """Create a converter for one page.

        Args:
            root (Path): Repository root.
            snippets (dict[str, str]): Imported component name to snippet path.
            where (str): The page, for error messages.
            problems (list[str]): Receives conversion errors.
        """
        self.root = root
        self.snippets = snippets
        self.where = where
        self.problems = problems

    def render(self, children: list) -> str:
        """Render a list of children.

        Args:
            children (list): Text pieces and Elements.

        Returns:
            str: Markdown.
        """
        return "".join(child if isinstance(child, str) else self.element(child) for child in children)

    def inner(self, element: Element) -> str:
        """Render and dedent the content of an element.

        Args:
            element (Element): The element.

        Returns:
            str: Markdown.
        """
        if element.name == "Steps":
            steps = [c for c in element.children if isinstance(c, Element) and c.name == "Step"]
            parts = []
            for number, step in enumerate(steps, 1):
                body = dedent(self.render(step.children))
                parts.append(f"**Step {number}: {step.attrs.get('title', '')}**\n\n{body}".rstrip())
            return "\n\n".join(parts)
        return dedent(self.render(element.children))

    def element(self, el: Element) -> str:
        """Render one element as Markdown.

        Args:
            el (Element): The element.

        Returns:
            str: Markdown, separated from its neighbours by blank lines.
        """
        name, attrs = el.name, el.attrs
        if name in self.snippets:
            return "\n\n" + self.snippet(self.snippets[name]) + "\n\n"
        if name == "Visibility":
            return "" if attrs.get("for") == "humans" else "\n\n" + self.inner(el) + "\n\n"
        if name in UNWRAP:
            caption = f"\n\n*{attrs['caption']}*" if attrs.get("caption") else ""
            return "\n\n" + self.inner(el) + caption + "\n\n"
        if name in CALLOUTS:
            body = self.inner(el)
            quoted = "\n".join(("> " + line).rstrip() for line in f"**{CALLOUTS[name]}:** {body}".split("\n"))
            return "\n\n" + quoted + "\n\n"
        if name == "Card":
            title = attrs.get("title", "")
            head = f"[{title}]({absolute(attrs['href'])})" if attrs.get("href") else f"**{title}**"
            body = self.inner(el)
            return "\n\n- " + indent_continuation(f"{head}: {body}" if body else head, "  ") + "\n\n"
        if name == "Step":
            return "\n\n" + f"**{attrs.get('title', '')}**\n\n{self.inner(el)}" + "\n\n"
        if name in TITLED:
            title = attrs.get("title", "")
            return "\n\n" + (f"**{title}**\n\n" if title else "") + self.inner(el) + "\n\n"
        if name in FIELDS:
            field = next((attrs[k] for k in ("name", "path", "query", "body", "header") if k in attrs), "")
            where = next((k for k in ("path", "query", "body", "header") if k in attrs), "")
            details = [d for d in (where, attrs.get("type", "")) if d]
            if attrs.get("required") == "true":
                details.append("required")
            if attrs.get("default"):
                details.append(f"default: `{attrs['default']}`")
            head = f"`{field}`" + (f" ({', '.join(details)})" if details else "")
            body = self.inner(el)
            return "\n\n- " + indent_continuation(f"{head}: {body}" if body else head, "  ") + "\n\n"
        if name == "Update":
            label = ": ".join(v for v in (attrs.get("label"), attrs.get("description")) if v)
            return "\n\n" + f"**{label}**\n\n{self.inner(el)}" + "\n\n"
        self.problems.append(f"{self.where}: unknown component <{name}>")
        return "\n\n" + self.inner(el) + "\n\n"

    def snippet(self, path: str) -> str:
        """Convert an imported snippet file.

        Args:
            path (str): The import path, such as "/snippets/news-api/x.mdx".

        Returns:
            str: The snippet as Markdown, code still as placeholders resolved.
        """
        file = self.root / path.lstrip("/")
        if not file.exists():
            self.problems.append(f"{self.where}: snippet {path} not found")
            return ""
        return mdx_to_markdown(file.read_text(encoding="utf-8"), self.root, f"{self.where} > {path}", self.problems)


def mdx_to_markdown(source: str, root: Path, where: str, problems: list[str]) -> str:
    """Convert the source of an MDX page or snippet to Markdown.

    Args:
        source (str): The MDX source, with or without frontmatter.
        root (Path): Repository root.
        where (str): The page, for error messages.
        problems (list[str]): Receives conversion errors.

    Returns:
        str: The Markdown body, without frontmatter.
    """
    body = re.sub(r"^---[ \t]*\n.*?\n---[ \t]*\n?", "", source, count=1, flags=re.DOTALL)
    text, blocks, spans = protect_code(body)
    snippets = {name: path for name, path in _IMPORT_RE.findall(text)}
    text = _IMPORT_RE.sub("", text)
    text = re.sub(r"\{/\*.*?\*/\}", "", text, flags=re.DOTALL)
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    markdown = Converter(root, snippets, where, problems).render(parse_tree(text, where, problems))
    markdown = absolutize_links(markdown)
    markdown = "\n".join(line.rstrip() for line in markdown.split("\n"))
    markdown = re.sub(r"\n{3,}", "\n\n", markdown).strip()
    return restore_code(markdown, blocks, spans)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


def resolve(spec: dict, node, depth: int = 0):
    """Follow a local $ref of an OpenAPI spec.

    Args:
        spec (dict): The spec.
        node: A schema, parameter or other object that may be a $ref.
        depth (int): Guard against reference loops.

    Returns:
        The referenced object, or the node itself.
    """
    while isinstance(node, dict) and "$ref" in node and depth < 20:
        target = spec
        for part in node["$ref"].lstrip("#/").split("/"):
            target = target.get(part, {}) if isinstance(target, dict) else {}
        node, depth = target, depth + 1
    return node


def one_line(text) -> str:
    """Collapse a description to one line.

    Args:
        text: The description, or None.

    Returns:
        str: The text on one line.
    """
    return " ".join(str(text or "").split())


def merge_schema(spec: dict, schema: dict) -> dict:
    """Resolve a schema and merge its allOf parts, and drop null from anyOf/oneOf.

    Args:
        spec (dict): The spec.
        schema (dict): The schema.

    Returns:
        dict: A schema with its properties in one place.
    """
    schema = resolve(spec, schema) or {}
    if "allOf" in schema:
        merged = {k: v for k, v in schema.items() if k != "allOf"}
        props, required = {}, list(merged.get("required", []))
        for part in schema["allOf"]:
            part = merge_schema(spec, part)
            props.update(part.get("properties", {}))
            required += part.get("required", [])
            for key, value in part.items():
                merged.setdefault(key, value)
        merged["properties"] = {**props, **merged.get("properties", {})}
        merged["required"] = required
        schema = merged
    for key in ("anyOf", "oneOf"):
        options = [o for o in schema.get(key, []) if resolve(spec, o).get("type") != "null"]
        if len(options) == 1:
            rest = {k: v for k, v in schema.items() if k != key}
            return {**merge_schema(spec, options[0]), **{k: v for k, v in rest.items() if k in ("description", "default")}}
    return schema


def type_name(spec: dict, schema: dict) -> str:
    """Describe the type of a schema in a few words.

    Args:
        spec (dict): The spec.
        schema (dict): The schema, possibly a $ref.

    Returns:
        str: For example "string", "array of Article" or "string or integer".
    """
    ref = schema.get("$ref", "") if isinstance(schema, dict) else ""
    schema = merge_schema(spec, schema)
    for key in ("anyOf", "oneOf"):
        if key in schema:
            names = [type_name(spec, o) for o in schema[key] if resolve(spec, o).get("type") != "null"]
            return " or ".join(dict.fromkeys(n for n in names if n)) or "any"
    kind = schema.get("type", "")
    if isinstance(kind, list):
        kind = " or ".join(k for k in kind if k != "null")
    if kind == "array":
        return f"array of {type_name(spec, schema.get('items', {}))}"
    if not kind and ref:
        return ref.rsplit("/", 1)[-1]
    return kind or ("object" if "properties" in schema else "any")


def schema_lines(spec: dict, schema: dict, indent: str, depth: int, seen: frozenset) -> list[str]:
    """List the fields of an object schema, nested objects included.

    Args:
        spec (dict): The spec.
        schema (dict): The object schema.
        indent (str): Indentation of this level.
        depth (int): Levels left to expand.
        seen (frozenset): $refs already being expanded, to stop loops.

    Returns:
        list[str]: Markdown list lines.
    """
    schema = merge_schema(spec, schema)
    required = set(schema.get("required", []))
    lines = []
    for name, prop in schema.get("properties", {}).items():
        ref = prop.get("$ref") or prop.get("items", {}).get("$ref", "") if isinstance(prop, dict) else ""
        resolved = merge_schema(spec, prop)
        details = [type_name(spec, prop)]
        if name in required:
            details.append("required")
        if resolved.get("default") not in (None, "", [], {}):
            details.append(f"default: `{json.dumps(resolved['default'], ensure_ascii=False)}`")
        line = f"{indent}- `{name}` ({', '.join(details)})"
        description = one_line(resolved.get("description") or (prop.get("description") if isinstance(prop, dict) else ""))
        if description:
            line += f": {description}"
        enum = resolved.get("enum") or merge_schema(spec, resolved.get("items", {})).get("enum")
        if enum:
            line += " One of: " + ", ".join(f"`{v}`" for v in enum if v is not None) + "."
        lines.append(line)
        child = resolved if resolved.get("type") != "array" else merge_schema(spec, resolved.get("items", {}))
        if depth > 0 and child.get("properties") and ref not in seen:
            lines += schema_lines(spec, child, indent + "  ", depth - 1, seen | {ref})
    return lines


def endpoint_markdown(spec: dict, method: str, path: str) -> str:
    """Write the reference of one endpoint from its OpenAPI operation.

    Args:
        spec (dict): The spec.
        method (str): HTTP method, lower case.
        path (str): The path, such as "/search".

    Returns:
        str: Markdown: method and path, description, parameters, body, responses.
    """
    operation = spec["paths"][path][method]
    servers = spec.get("servers") or [{}]
    parts = [f"`{method.upper()} {servers[0].get('url', '')}{path}`"]
    if operation.get("description"):
        parts.append(operation["description"].strip())

    params = [resolve(spec, p) for p in spec["paths"][path].get("parameters", []) + operation.get("parameters", [])]
    if params:
        lines = []
        for p in params:
            schema = p.get("schema", {})
            details = [p.get("in", ""), type_name(spec, schema)]
            if p.get("required"):
                details.append("required")
            default = merge_schema(spec, schema).get("default")
            if default not in (None, "", [], {}):
                details.append(f"default: `{json.dumps(default, ensure_ascii=False)}`")
            line = f"- `{p.get('name')}` ({', '.join(d for d in details if d)})"
            description = one_line(p.get("description") or merge_schema(spec, schema).get("description"))
            if description:
                line += f": {description}"
            enum = merge_schema(spec, schema).get("enum") or merge_schema(spec, merge_schema(spec, schema).get("items", {})).get("enum")
            if enum:
                line += " One of: " + ", ".join(f"`{v}`" for v in enum if v is not None) + "."
            lines.append(line)
        parts.append("## Parameters\n\n" + "\n".join(lines))

    body = resolve(spec, operation.get("requestBody", {}))
    for content_type, media in (body.get("content") or {}).items():
        lines = schema_lines(spec, media.get("schema", {}), "", 3, frozenset())
        text = f"## Request body (`{content_type}`)"
        if body.get("required"):
            text += ", required"
        parts.append(text + ("\n\n" + "\n".join(lines) if lines else ""))
        break

    responses = []
    for status, response in (operation.get("responses") or {}).items():
        response = resolve(spec, response)
        line = f"### {status}"
        if response.get("description"):
            line += f"\n\n{response['description'].strip()}"
        for content_type, media in (response.get("content") or {}).items():
            schema = media.get("schema", {})
            fields = schema_lines(spec, schema, "", 2, frozenset()) if str(status).startswith("2") else []
            line += f"\n\n`{content_type}`: {type_name(spec, schema)}"
            if fields:
                line += "\n\n" + "\n".join(fields)
            break
        responses.append(line)
    if responses:
        parts.append("## Responses\n\n" + "\n\n".join(responses))
    return absolutize_links("\n\n".join(parts))


def find_spec(name: str, root: Path) -> str | None:
    """Find the spec file an `openapi:` frontmatter names, such as "news-api-v3".

    Args:
        name (str): The spec name or repo-relative path.
        root (Path): Repository root.

    Returns:
        str | None: The repo-relative path of the spec, or None.
    """
    if (root / name.lstrip("/")).is_file():
        return name.lstrip("/")
    for ext in (".yml", ".yaml", ".json"):
        matches = sorted(p for p in root.rglob(f"{name}{ext}") if "node_modules" not in p.parts)
        if matches:
            return matches[0].relative_to(root).as_posix()
    return None


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------


def page_block(title: str, url: str, section: str, description: str, body: str) -> str:
    """Assemble one page of the output.

    Args:
        title (str): Page title.
        url (str): Page URL.
        section (str): Where the page sits in the docs.
        description (str): Page description, may be empty.
        body (str): Page text.

    Returns:
        str: The page block.
    """
    head = f"# {title}\nSource: {url}\nSection: {section}"
    return "\n\n".join(part for part in (head, description.strip(), body.strip()) if part)


def endpoint_page(entry: str, section: str, spec_path: str | None, root: Path, problems: list[str]) -> str:
    """Write an endpoint page that Mintlify generates from a docs.json entry like "GET /search".

    Args:
        entry (str): The navigation entry.
        section (str): Where the page sits.
        spec_path (str | None): The spec of the navigation group.
        root (Path): Repository root.
        problems (list[str]): Receives entries that cannot be resolved.

    Returns:
        str: The page block, or "" when the entry cannot be resolved.
    """
    match = OPENAPI_ENDPOINT_RE.match(entry)
    spec = load_spec(spec_path, root) if spec_path else {}
    method, path = match.group(1).lower(), match.group(2)
    try:
        operation = spec["paths"][path][method]
        tag, summary = operation["tags"][0], operation["summary"]
    except (KeyError, IndexError, TypeError):
        problems.append(f"{entry} (not found in {spec_path})")
        return ""
    url = f"{BASE_URL}/api-reference/{slugify(tag)}/{slugify(summary)}"
    return page_block(summary, url, section, "", endpoint_markdown(spec, method, path))


def mdx_page(page: str, section: str, root: Path, problems: list[str]) -> str:
    """Write a page that has an .mdx file, with its endpoint reference when it has `openapi:`.

    Args:
        page (str): The page path from docs.json.
        section (str): Where the page sits.
        root (Path): Repository root.
        problems (list[str]): Receives conversion errors.

    Returns:
        str: The page block.
    """
    file = next((root / f"{page}{ext}" for ext in (".mdx", ".md") if (root / f"{page}{ext}").exists()), None)
    if file is None:
        problems.append(f"{page}: no .mdx file")
        return ""
    source = file.read_text(encoding="utf-8")
    fm = parse_frontmatter(source)
    title = fm.get("title") or fm.get("sidebarTitle") or page.rsplit("/", 1)[-1].replace("-", " ").title()
    body = mdx_to_markdown(source, root, page, problems)

    if fm.get("openapi"):
        parts = str(fm["openapi"]).split()
        spec_path = find_spec(parts[0], root) if len(parts) == 3 else None
        spec = load_spec(spec_path, root) if spec_path else {}
        try:
            reference = endpoint_markdown(spec, parts[1].lower(), parts[2])
        except (KeyError, IndexError, TypeError):
            problems.append(f"{page}: openapi {fm['openapi']!r} not found")
            reference = ""
        body = "\n\n".join(p for p in (reference, body) if p)
    return page_block(str(title), f"{BASE_URL}/{page}", section, str(fm.get("description") or ""), body)


def generate(root: Path) -> tuple[str, list[str], int]:
    """Build llms-full.txt from docs.json, the pages and the OpenAPI specs.

    Args:
        root (Path): Repository root.

    Returns:
        tuple[str, list[str], int]: The content, the problems found (a
        non-empty list is a hard error) and the number of pages.
    """
    docs_json = json.loads((root / DOCS_JSON_PATH).read_text(encoding="utf-8"))
    problems: list[str] = []
    blocks = []
    for entry, section, spec_path in nav_entries(docs_json):
        if entry.startswith(("http://", "https://")):
            continue
        if OPENAPI_ENDPOINT_RE.match(entry):
            block = endpoint_page(entry, section, spec_path, root, problems)
        else:
            block = mdx_page(entry, section, root, problems)
        if block:
            blocks.append(block)
    content = HEADER + "\n" + "\n\n\n".join(blocks)
    for leftover in sorted(set(re.findall(r"\x00CODE\d+\x00|\x01\d+\x01", content))):
        problems.append(f"placeholder left in output: {leftover!r}")
    return content.rstrip("\n") + "\n", problems, len(blocks)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    """Write llms-full.txt, or check that it is up to date with --check."""
    parser = argparse.ArgumentParser(
        description="Generate llms-full.txt for the NewsCatcher docs.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--output", default=OUTPUT_PATH, metavar="FILE", help=f"Output file path (default: {OUTPUT_PATH})")
    parser.add_argument("--check", action="store_true", help="Exit with code 1 if the output file would change.")
    args = parser.parse_args()

    script_dir = Path(__file__).resolve().parent
    root = script_dir.parent if script_dir.name == "scripts" else script_dir
    output_path = root / args.output

    content, problems, pages = generate(root)
    if problems:
        print(f"\nFAIL  {len(problems)} problem(s):\n", file=sys.stderr)
        for item in problems:
            print(f"   {item}", file=sys.stderr)
        sys.exit(1)

    if args.check:
        if not output_path.exists() or output_path.read_text(encoding="utf-8") != content:
            print(f"FAIL  {args.output} is out of date.\n   Run: npm run llms:generate  and commit the result.", file=sys.stderr)
            sys.exit(1)
        print(f"OK  {args.output} is up to date ({pages} pages).")
        return

    output_path.write_text(content, encoding="utf-8", newline="\n")
    print(f"OK  Generated {args.output} ({pages} pages, {len(content) // 1024} KB).")


if __name__ == "__main__":
    main()
