"""Map ParsedBom → Lithium via existing BOMCSVForm (Add all subparts path)."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.utils.translation import gettext as _

from bom.forms import BOMCSVForm
from bom.models import Assembly, Organization, Part, PartRevision

from lithium_systemgroup import (
    AmbiguousBomMatch,
    BomListEntry,
    BomLine,
    NoBomMatch,
    ParsedBom,
    SystemGroupClient,
    SystemGroupClientError,
    SystemGroupError,
    SystemGroupParseError,
    extract_bom_id_from_url,
    list_revisions_for_part,
    load_bom_list_entries,
    parse_bom_document,
    resolve_bom_from_list,
)

CSV_COLUMNS = [
    "level",
    "part_number",
    "quantity",
    "revision",
    "description",
    "reference",
    "manufacturer_name",
    "manufacturer_part_number",
    "dnp",
]


@dataclass
class ImportResult:
    successes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    parent_part: Part | None = None
    dry_run: bool = False
    row_count: int = 0
    resolved_bom_id: str | None = None
    candidates: list[BomListEntry] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


class SystemGroupImportError(SystemGroupError):
    """User-facing failure before/during SystemGroup import orchestration."""


class ExistingBomConflict(SystemGroupImportError):
    """Target Lithium revision already has a BoM tree; user must keep or replace."""

    def __init__(self, part: Part, part_revision: PartRevision, subpart_count: int):
        self.part = part
        self.part_revision = part_revision
        self.subpart_count = subpart_count
        pn = part.full_part_number()
        rev = part_revision.revision
        super().__init__(
            f"Part {pn} revision {rev} already has {subpart_count} BoM line(s). "
            "Choose keep (append) or replace."
        )


class NestedBomDependencyError(SystemGroupImportError):
    """A missing child (or nested child) could not be resolved from the CRM BoM list."""

    def __init__(self, part_number: str, *, detail: str | None = None):
        self.part_number = part_number
        message = detail or _(
            "Child part '%(pn)s' is not in Lithium and no CRM BoM matched. "
            "Import aborted; nothing was written."
        ) % {"pn": part_number}
        super().__init__(message)


@dataclass
class UnresolvedNestedChild:
    """A missing nested child BoM whose material type could not be inferred."""

    part_number: str
    revision: str
    description: str
    bom_id: str


class NestedMaterialSelectionRequired(SystemGroupImportError):
    """One or more missing nested child BoMs need user-selected material types."""

    def __init__(self, children: list[UnresolvedNestedChild]):
        self.children = children
        pns = ", ".join(c.part_number for c in children)
        super().__init__(
            _("Select a material type for nested child BoM(s): %(pns)s.")
            % {"pns": pns}
        )


def parsed_bom_to_csv_bytes(
    parsed: ParsedBom,
    *,
    include_parent_row: bool,
) -> bytes:
    """Serialize ParsedBom lines to the CSV shape BOMCSVForm expects."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_COLUMNS, extrasaction="ignore")
    writer.writeheader()

    if include_parent_row and parsed.parent_part_number:
        parent = BomLine(
            part_number=parsed.parent_part_number,
            quantity="1",
            revision=parsed.parent_revision or "1",
            description=parsed.parent_description
            or parsed.parent_part_number
            or "SystemGroup BoM parent",
            level=0,
        )
        writer.writerow(parent.as_csv_row())

    for line in parsed.lines:
        row = line.as_csv_row()
        if include_parent_row and parsed.parent_part_number:
            # Keep relative indent under synthetic level-0 parent
            try:
                lvl = int(row["level"])
            except ValueError:
                lvl = 1
            if lvl < 1:
                lvl = 1
            row["level"] = str(lvl)
        elif not include_parent_row:
            row["level"] = "1"
        writer.writerow(row)

    return buf.getvalue().encode("utf-8")


def resolve_parent_part(
    organization: Organization,
    parent_part_number: str | None,
) -> Part | None:
    if not parent_part_number:
        return None
    try:
        return Part.from_part_number(parent_part_number.strip(), organization)
    except (Part.DoesNotExist, AttributeError):
        return None


def _revision_subpart_count(part_revision: PartRevision | None) -> int:
    if part_revision is None or part_revision.assembly_id is None:
        return 0
    return part_revision.assembly.subparts.count()


def find_existing_lithium_bom(
    organization: Organization,
    part_number: str | None,
    revision: str | None,
) -> tuple[Part, PartRevision] | None:
    """Return (part, revision) when Lithium already has BoM lines for that PN/rev."""
    part = resolve_parent_part(organization, part_number)
    if part is None:
        return None
    rev = (revision or "").strip()
    if rev:
        part_revision = PartRevision.objects.filter(part=part, revision=rev).first()
    else:
        part_revision = part.latest()
    if part_revision is None or _revision_subpart_count(part_revision) == 0:
        return None
    return part, part_revision


def lithium_bom_page_url(
    organization: Organization,
    part_number: str | None,
    revision: str | None,
) -> str | None:
    """URL of the Lithium revision page when that revision already has a BoM."""
    from django.urls import reverse

    found = find_existing_lithium_bom(organization, part_number, revision)
    if found is None:
        return None
    part, part_revision = found
    if part_revision == part.latest():
        return reverse("bom:part-info", kwargs={"part_id": part.id})
    return reverse(
        "bom:part-info-history",
        kwargs={"part_id": part.id, "part_revision_id": part_revision.id},
    )


def annotate_revision_candidates_with_lithium_boms(
    organization: Organization,
    entries: list,
) -> list:
    """Attach ``lithium_bom_url`` on each CRM revision row (None if no Lithium BoM)."""
    for entry in entries:
        entry.lithium_bom_url = lithium_bom_page_url(
            organization,
            getattr(entry, "part_number", None),
            getattr(entry, "revision", None),
        )
    return entries


_FRIT_PN_RE = re.compile(r"^[0-9]{4}[A-Z][0-9]{3}$")
_POWDER_PN_RE = re.compile(r"^[A-Z]P[A-Z][0-9]{4}$")
_COMPOUND_PN_RE = re.compile(r"^[A-Z]{3}[0-9]{4}$")


def _resolve_org_product_type_code(
    organization: Organization,
    code: str,
    fallback_name: str,
) -> str | None:
    by_code = organization.product_types_by_code()
    if code in by_code:
        return code
    target_name = fallback_name.casefold()
    for pt in by_code.values():
        if pt.name.strip().casefold() == target_name:
            return pt.code
    return None


def infer_product_type_code_from_part_number(
    organization: Organization,
    part_number: str,
) -> str | None:
    """Infer an organization ProductType code from a part number.

    Rules are evaluated in strict order (first match wins):
    1. Starts with ``KR`` -> ink (``ink``)
    2. 4 digits + 1 letter + 3 digits -> frit (``with_loi``)
    3. 1 letter + ``P`` + 1 letter + 4 digits -> powder (``powder``)
    4. 3 letters + 4 digits -> compound (``no_loi``)
    """
    pn = (part_number or "").strip().upper()
    if not pn:
        return None
    target: tuple[str, str] | None = None
    if pn.startswith("KR"):
        target = ("ink", "Ink")
    elif _FRIT_PN_RE.match(pn):
        target = ("with_loi", "Frit")
    elif _POWDER_PN_RE.match(pn):
        target = ("powder", "Powder")
    elif _COMPOUND_PN_RE.match(pn):
        target = ("no_loi", "Compound")
    if target is None:
        return None
    return _resolve_org_product_type_code(organization, target[0], target[1])


def first_product_type_code(organization: Organization, *, has_bom: bool) -> str | None:
    """Return the first org product-type code with the given has_bom flag."""
    organization.ensure_default_product_types()
    for pt in organization.product_types.all():
        if pt.has_bom is has_bom:
            return pt.code
    return None


def ensure_parent_revision(
    organization: Organization,
    *,
    part: Part,
    revision: str,
    description: str = "",
    material: str | None = None,
) -> PartRevision:
    """Return existing PartRevision or create one (with empty assembly)."""
    rev = (revision or "").strip() or "1"
    existing = PartRevision.objects.filter(part=part, revision=rev).first()
    if existing is not None:
        return existing
    assembly = Assembly.objects.create()
    kwargs = {
        "part": part,
        "revision": rev,
        "description": (description or "").strip() or part.full_part_number(),
        "assembly": assembly,
    }
    if material:
        kwargs["material"] = material
    return PartRevision.objects.create(**kwargs)


@dataclass
class _NestedImportContext:
    """Shared state while resolving missing child BoMs depth-first."""

    organization: Organization
    client: SystemGroupClient | None = None
    list_html: str | None = None
    list_json: str | None = None
    list_path: str | Path | None = None
    list_entries: list[BomListEntry] | None = None
    dry_run: bool = False
    visiting: set[str] = field(default_factory=set)
    result: ImportResult = field(default_factory=ImportResult)
    # Optional offline map bom_id → (body, content_type) for tests.
    bom_documents: dict[str, tuple[str, str]] | None = None
    nested_materials: dict[str, str] = field(default_factory=dict)
    require_material_selection: bool = False
    unresolved_children: list[UnresolvedNestedChild] = field(default_factory=list)
    unresolved_seen: set[str] = field(default_factory=set)


def _missing_child_part_numbers(organization: Organization, parsed: ParsedBom) -> list[tuple[str, str | None]]:
    """Return unique (part_number, line_revision) for lines whose Part is absent."""
    seen: set[str] = set()
    out: list[tuple[str, str | None]] = []
    for line in parsed.lines:
        pn = (line.part_number or "").strip()
        if not pn or pn in seen:
            continue
        seen.add(pn)
        if resolve_parent_part(organization, pn) is not None:
            continue
        rev = (line.revision or "").strip() or None
        out.append((pn, rev))
    return out


def _offline_list_available(ctx: _NestedImportContext) -> bool:
    return ctx.list_entries is not None or any(
        x is not None for x in (ctx.list_html, ctx.list_json, ctx.list_path)
    )


def _load_list_entries_for_nested(ctx: _NestedImportContext) -> list[BomListEntry]:
    """Cache offline / already-loaded CRM BoM list rows for nested lookups."""
    if ctx.list_entries is not None:
        return ctx.list_entries
    if not _offline_list_available(ctx):
        raise SystemGroupImportError(
            _(
                "Cannot resolve missing child parts without the CRM BoM list. "
                "Log in to SystemGroup or provide a BoM list."
            )
        )
    ctx.list_entries = load_bom_list_entries(
        client=ctx.client,
        list_html=ctx.list_html,
        list_json=ctx.list_json,
        list_path=ctx.list_path,
    )
    return ctx.list_entries


def _resolve_child_bom_list_entry(
    ctx: _NestedImportContext,
    part_number: str,
    revision: str | None,
) -> BomListEntry:
    """Find a CRM BoM list row for a missing child PN.

    When ``revision`` is unset, uses the first match (revision then bom_id sort)
    and records a warning. When set, requires an exact revision match.

    Offline list fixtures are scanned once and cached; live CRM uses a
    per-PN Number Contains search (no full catalog walk).
    """
    pn = (part_number or "").strip()
    rev = (revision or "").strip() or None
    if not _offline_list_available(ctx) and ctx.client is None:
        raise SystemGroupImportError(
            _(
                "Cannot resolve missing child parts without the CRM BoM list. "
                "Log in to SystemGroup or provide a BoM list."
            )
        )
    try:
        if _offline_list_available(ctx):
            search = list_revisions_for_part(
                pn,
                entries=_load_list_entries_for_nested(ctx),
                max_results=None,
            )
        else:
            search = list_revisions_for_part(
                pn,
                client=ctx.client,
                max_results=None,
            )
    except NoBomMatch as exc:
        raise NestedBomDependencyError(pn) from exc
    except SystemGroupError as exc:
        raise NestedBomDependencyError(pn, detail=str(exc)) from exc

    rows = list(search.entries)
    if not rows:
        raise NestedBomDependencyError(pn)

    if rev:
        by_rev = [
            e
            for e in rows
            if (e.revision or "").strip().casefold() == rev.casefold()
        ]
        if not by_rev:
            raise NestedBomDependencyError(
                pn,
                detail=_(
                    "Child part '%(pn)s' revision '%(rev)s' is not in Lithium and "
                    "no CRM BoM matched that revision. Import aborted; nothing "
                    "was written."
                )
                % {"pn": pn, "rev": rev},
            )
        return by_rev[0]

    entry = rows[0]
    ctx.result.warnings.append(
        _(
            "No revision selected for child '%(pn)s'; imported CRM revision "
            "'%(rev)s' (first match)."
        )
        % {"pn": pn, "rev": entry.revision or ""}
    )
    return entry


def _fetch_parsed_bom_for_entry(
    ctx: _NestedImportContext,
    entry: BomListEntry,
) -> ParsedBom:
    bom_id = (entry.bom_id or "").strip()
    if not bom_id:
        raise NestedBomDependencyError(
            entry.part_number or "?",
            detail=_(
                "CRM BoM list row for '%(pn)s' has no BoM id."
            )
            % {"pn": entry.part_number or "?"},
        )
    if ctx.bom_documents and bom_id in ctx.bom_documents:
        body, ctype = ctx.bom_documents[bom_id]
        return parse_bom_document(body, content_type=ctype)
    if ctx.client is None:
        raise SystemGroupImportError(
            _(
                "Cannot fetch nested BoM %(bom_id)s for '%(pn)s' without a "
                "SystemGroup client."
            )
            % {"bom_id": bom_id, "pn": entry.part_number or "?"}
        )
    try:
        body, ctype = ctx.client.fetch_bom(bom_id)
        return parse_bom_document(body, content_type=ctype)
    except (SystemGroupClientError, SystemGroupParseError, OSError) as exc:
        raise NestedBomDependencyError(
            entry.part_number or "?",
            detail=_(
                "Failed to fetch nested CRM BoM %(bom_id)s for '%(pn)s': %(err)s. "
                "Import aborted; nothing was written."
            )
            % {
                "bom_id": bom_id,
                "pn": entry.part_number or "?",
                "err": exc,
            },
        ) from exc


def import_missing_child_boms(
    organization: Organization,
    parsed: ParsedBom,
    *,
    client: SystemGroupClient | None = None,
    list_html: str | None = None,
    list_json: str | None = None,
    list_path: str | Path | None = None,
    list_entries: list[BomListEntry] | None = None,
    bom_documents: dict[str, tuple[str, str]] | None = None,
    dry_run: bool = False,
    nested_materials: dict[str, str] | None = None,
    require_material_selection: bool = False,
    _ctx: _NestedImportContext | None = None,
) -> ImportResult:
    """Import CRM BoMs for children missing in Lithium, depth-first.

    For each child PN absent from Lithium, search the same CRM BoM list. If
    found, import that child's BoM first (recursing for its missing children).
    If not found, raise ``NestedBomDependencyError`` so the caller can abort
    without writing the parent BoM.
    """
    is_root = _ctx is None
    ctx = _ctx or _NestedImportContext(
        organization=organization,
        client=client,
        list_html=list_html,
        list_json=list_json,
        list_path=list_path,
        list_entries=list_entries,
        bom_documents=bom_documents,
        dry_run=dry_run,
        nested_materials=dict(nested_materials or {}),
        require_material_selection=require_material_selection,
    )
    fallback_material = first_product_type_code(organization, has_bom=True)
    valid_codes = set(organization.product_types_by_code().keys())
    has_multiple_bom_types = len(organization.product_type_codes(has_bom=True)) > 1

    for pn, line_rev in _missing_child_part_numbers(organization, parsed):
        # Re-check: a sibling import may have just created this part.
        if resolve_parent_part(organization, pn) is not None:
            continue
        if pn in ctx.visiting:
            raise NestedBomDependencyError(
                pn,
                detail=_(
                    "Circular BoM dependency while importing nested child "
                    "'%(pn)s'. Import aborted; nothing was written."
                )
                % {"pn": pn},
            )
        entry = _resolve_child_bom_list_entry(ctx, pn, line_rev)
        child_parsed = _fetch_parsed_bom_for_entry(ctx, entry)
        if not child_parsed.parent_part_number:
            child_parsed.parent_part_number = pn
        if not child_parsed.parent_revision:
            child_parsed.parent_revision = (entry.revision or "").strip() or "1"

        explicit_mat = (ctx.nested_materials.get(pn) or "").strip()
        if explicit_mat and explicit_mat in valid_codes:
            child_mat = explicit_mat
        else:
            inferred = infer_product_type_code_from_part_number(organization, pn)
            if inferred:
                child_mat = inferred
            elif (
                ctx.require_material_selection
                and not ctx.dry_run
                and has_multiple_bom_types
            ):
                if pn not in ctx.unresolved_seen:
                    ctx.unresolved_seen.add(pn)
                    ctx.unresolved_children.append(
                        UnresolvedNestedChild(
                            part_number=pn,
                            revision=child_parsed.parent_revision or "",
                            description=(
                                child_parsed.parent_description
                                or entry.description
                                or ""
                            ).strip(),
                            bom_id=str(entry.bom_id or ""),
                        )
                    )
                child_mat = fallback_material
            else:
                child_mat = fallback_material
                if child_mat:
                    ctx.result.warnings.append(
                        _(
                            "No material type rule matched nested child '%(pn)s'; "
                            "defaulted to '%(mat)s'."
                        )
                        % {"pn": pn, "mat": child_mat}
                    )

        ctx.visiting.add(pn)
        try:
            import_missing_child_boms(
                organization,
                child_parsed,
                _ctx=ctx,
            )
            child_result = import_parsed_bom(
                organization,
                child_parsed,
                parent_part_number=pn,
                parent_revision=child_parsed.parent_revision,
                material=child_mat,
                dry_run=ctx.dry_run,
            )
        finally:
            ctx.visiting.discard(pn)

        ctx.result.successes.extend(child_result.successes)
        ctx.result.warnings.extend(child_result.warnings)
        ctx.result.errors.extend(child_result.errors)
        if not child_result.ok:
            raise NestedBomDependencyError(
                pn,
                detail=_(
                    "Nested import of child '%(pn)s' failed: %(err)s. "
                    "Import aborted; nothing was written."
                )
                % {
                    "pn": pn,
                    "err": "; ".join(child_result.errors) or "unknown error",
                },
            )
        ctx.result.successes.append(
            _(
                "Imported nested BoM for '%(pn)s' revision '%(rev)s' before parent."
            )
            % {"pn": pn, "rev": child_parsed.parent_revision or entry.revision or ""}
        )

    if is_root and ctx.unresolved_children:
        raise NestedMaterialSelectionRequired(ctx.unresolved_children)

    return ctx.result


def import_parsed_bom(
    organization: Organization,
    parsed: ParsedBom,
    *,
    parent_part: Part | None = None,
    parent_part_number: str | None = None,
    parent_revision: str | None = None,
    existing_bom_action: str | None = None,
    material: str | None = None,
    dry_run: bool = False,
) -> ImportResult:
    """Import ParsedBom using BOMCSVForm (same semantics as part-upload-bom).

    Resolution order for parent:
    1. Explicit ``parent_part`` instance (+ optional ``parent_revision``)
    2. ``parent_part_number`` / ``parsed.parent_part_number`` looked up in Lithium
    3. If part exists but revision does not, create the revision
    4. If part is missing, emit level-0 CSV so BOMCSVForm creates part+revision
    5. If the target revision already has a BoM tree and ``existing_bom_action``
       is unset, raise ``ExistingBomConflict`` (keep vs replace)
    """
    result = ImportResult(dry_run=dry_run)
    if not parsed.lines:
        result.errors.append("Parsed BoM has no line items.")
        return result

    resolved = parent_part
    # Explicit UI/CLI parent wins over CRM header values.
    explicit_pn = (parent_part_number or "").strip() or None
    explicit_rev = (parent_revision or "").strip() or None
    pn = explicit_pn or (parsed.parent_part_number or "").strip() or None
    rev = explicit_rev or (parsed.parent_revision or "").strip() or None
    if explicit_pn:
        parsed.parent_part_number = explicit_pn
    elif pn and not parsed.parent_part_number:
        parsed.parent_part_number = pn
    if explicit_rev:
        parsed.parent_revision = explicit_rev
    elif rev and not parsed.parent_revision:
        parsed.parent_revision = rev
    if resolved is None and pn:
        resolved = resolve_parent_part(organization, pn)

    parent_part_revision: PartRevision | None = None
    include_parent_row = False
    action = (existing_bom_action or "").strip().lower() or None
    # Parent material: explicit > PN inference > first has_bom=True type.
    # New children use first raw type (has_bom=False).
    parent_material = (material or "").strip() or None
    if parent_material is None and pn:
        parent_material = infer_product_type_code_from_part_number(organization, pn)
    if parent_material is None and (
        resolved is None
        or PartRevision.objects.filter(
            part=resolved,
            revision=rev
            or (resolved.latest().revision if resolved.latest() is not None else "1"),
        ).first()
        is None
    ):
        parent_material = first_product_type_code(organization, has_bom=True)
    child_material = first_product_type_code(organization, has_bom=False)

    if resolved is not None:
        # Part exists — use/create the requested revision (default latest or "1").
        target_rev = rev or (
            resolved.latest().revision if resolved.latest() is not None else "1"
        )
        parent_part_revision = ensure_parent_revision(
            organization,
            part=resolved,
            revision=target_rev,
            description=parsed.parent_description or "",
            material=parent_material,
        )
        count = _revision_subpart_count(parent_part_revision)
        if count > 0 and action not in ("keep", "replace"):
            if dry_run:
                result.warnings.append(
                    f"Dry run: {resolved.full_part_number()} rev "
                    f"{parent_part_revision.revision} already has {count} "
                    "BoM line(s); a real import would ask keep vs replace."
                )
            else:
                raise ExistingBomConflict(resolved, parent_part_revision, count)
        if (
            not dry_run
            and action == "replace"
            and parent_part_revision.assembly_id
        ):
            parent_part_revision.assembly.subparts.all().delete()
            parent_part_revision.clear_bom_unit_cost_cache()
            result.warnings.append(
                f"Replaced existing BoM on {resolved.full_part_number()} "
                f"rev {parent_part_revision.revision}."
            )
        elif action == "keep" and count > 0:
            result.warnings.append(
                f"Keeping existing BoM on {resolved.full_part_number()} "
                f"rev {parent_part_revision.revision}; new lines will append."
            )
    else:
        # Missing part — BOMCSVForm creates from a level-0 parent row.
        if not parsed.parent_part_number:
            result.errors.append(
                "No parent part: enter Part ID + Revision, or ensure the CRM BoM "
                "header includes a parent part number so one can be created."
            )
            return result
        if not parsed.parent_revision:
            parsed.parent_revision = rev or "1"
        include_parent_row = True

    csv_bytes = parsed_bom_to_csv_bytes(parsed, include_parent_row=include_parent_row)
    result.row_count = len(parsed.lines) + (1 if include_parent_row else 0)

    if dry_run:
        where = (
            f"create parent {parsed.parent_part_number}/{parsed.parent_revision}"
            if include_parent_row
            else (
                f"under {resolved.full_part_number()} "
                f"rev {parent_part_revision.revision if parent_part_revision else '?'}"
            )
        )
        result.successes.append(
            f"Dry run: would import {len(parsed.lines)} line(s) ({where})."
        )
        result.parent_part = resolved
        return result

    upload = SimpleUploadedFile("systemgroup_bom.csv", csv_bytes, content_type="text/csv")
    form = BOMCSVForm(
        data={},
        files={"file": upload},
        parent_part=resolved if not include_parent_row else None,
        parent_part_revision=parent_part_revision if not include_parent_row else None,
        organization=organization,
        parent_material=parent_material if include_parent_row else None,
        default_material=child_material,
    )
    if form.is_valid():
        result.successes.extend(form.successes)
        result.warnings.extend(form.warnings)
        if resolved is not None:
            result.parent_part = resolved
        elif parsed.parent_part_number:
            result.parent_part = resolve_parent_part(
                organization, parsed.parent_part_number
            )
    else:
        # BOMCSVForm stores row errors as non-field / field errors
        for err in form.errors.get("__all__", form.errors.get(None, [])):
            result.errors.append(str(err))
        for field_name, errs in form.errors.items():
            if field_name in (None, "__all__"):
                continue
            for err in errs:
                result.errors.append(f"{field_name}: {err}")
        if not result.errors:
            result.errors.append(str(form.errors))
        # Partial successes still useful to surface
        if getattr(form, "successes", None):
            result.successes.extend(form.successes)
        if getattr(form, "warnings", None):
            result.warnings.extend(form.warnings)

    return result


def run_systemgroup_import(
    organization: Organization,
    *,
    bom_id: str | None = None,
    crm_url: str | None = None,
    parent_part_number: str | None = None,
    parent_revision: str | None = None,
    html_content: str | None = None,
    json_content: str | None = None,
    html_path: str | Path | None = None,
    json_path: str | Path | None = None,
    dry_run: bool = False,
    client: SystemGroupClient | None = None,
    user_meta=None,
    from_list: bool = False,
    list_html: str | None = None,
    list_json: str | None = None,
    list_path: str | Path | None = None,
    parent_description: str | None = None,
    existing_bom_action: str | None = None,
    material: str | None = None,
    bom_documents: dict[str, tuple[str, str]] | None = None,
    nested_materials: dict[str, str] | None = None,
    require_nested_material_selection: bool = False,
) -> ImportResult:
    """Shared entry used by the management command and Admin UI.

    Source priority: json_content/path → html_content/path → live CRM fetch by
    bom_id (or id extracted from crm_url / resolved from BoM list).

    Live credentials: injected ``client``, else ``user_meta`` (GUI per-user
    username/password + organization CRM base URL), else CRM_* env (CLI).

    When ``bom_id`` / ``crm_url`` are omitted and ``from_list`` is true (or a
    parent part number is set), the CRM BoM list is fetched and matched by
    parent part number and optional selected ``parent_revision`` (CRM «کد BOM»
    suffix). Missing Lithium parts/revisions are created. If the target
    revision already has a BoM tree, ``existing_bom_action`` must be
    ``keep`` or ``replace`` (else ``ExistingBomConflict``).

    Missing child parts are resolved from the same CRM BoM list first
    (recursive, child-before-parent). Unresolved nested dependencies abort
    the whole import (no partial parent BoM). ``bom_documents`` supplies
    offline ``bom_id → (body, content_type)`` for nested fetches in tests.
    """
    from .access import client_for_user_meta

    resolved_bom_id = (bom_id or "").strip() or None
    if not resolved_bom_id and crm_url:
        resolved_bom_id = extract_bom_id_from_url(crm_url)

    parent_pn = (parent_part_number or "").strip() or None
    # Explicit selected revision only — never latest() for CRM list matching.
    parent_rev = (parent_revision or "").strip() or None
    parent_part = None
    parent_desc = (parent_description or "").strip() or None
    if parent_pn:
        parent_part = resolve_parent_part(organization, parent_pn)
        if parent_desc is None and parent_part is not None and parent_rev is None:
            latest = parent_part.latest()
            if latest is not None and latest.description:
                parent_desc = latest.description

    offline_edit = any(
        x is not None
        for x in (json_content, json_path, html_content, html_path)
    )
    explicit_list = bool(from_list or list_html or list_json or list_path)
    # Auto-resolve by parent when live-fetching; explicit --from-list / list
    # fixtures also resolve even alongside offline Edit HTML/JSON.
    should_resolve_list = not resolved_bom_id and (
        explicit_list or (bool(parent_pn) and not offline_edit)
    )

    def ensure_client() -> SystemGroupClient:
        nonlocal client
        if client is None:
            try:
                if user_meta is not None:
                    client = client_for_user_meta(user_meta)
                else:
                    client = SystemGroupClient()
            except SystemGroupClientError as exc:
                # Surface as ImportError so GUI/CLI catch one exception type.
                raise SystemGroupImportError(str(exc)) from exc
        return client

    list_entry: BomListEntry | None = None
    try:
        if should_resolve_list:
            needs_live_list = (
                list_html is None and list_json is None and list_path is None
            )
            list_entry = resolve_bom_from_list(
                part_number=parent_pn,
                description=parent_desc if parent_pn else None,
                revision=parent_rev if parent_pn else None,
                client=ensure_client() if needs_live_list else client,
                list_html=list_html,
                list_json=list_json,
                list_path=list_path,
            )
            resolved_bom_id = list_entry.bom_id
            # Prefer list-row PN/rev when the user only typed a bare PN.
            if not parent_pn and list_entry.part_number:
                parent_pn = list_entry.part_number
            if not parent_rev and list_entry.revision:
                parent_rev = list_entry.revision

        if json_content is not None:
            parsed = parse_bom_document(json_content, content_type="application/json")
        elif json_path is not None:
            content = Path(json_path).read_text(encoding="utf-8")
            parsed = parse_bom_document(content, content_type="application/json")
        elif html_content is not None:
            parsed = parse_bom_document(html_content, content_type="text/html")
        elif html_path is not None:
            content = Path(html_path).read_text(encoding="utf-8")
            parsed = parse_bom_document(content, content_type="text/html")
        else:
            if not resolved_bom_id:
                raise SystemGroupImportError(
                    "Provide Part ID + Revision, a BoM id / Edit URL, "
                    "--from-list, or an HTML/JSON upload."
                )
            body, ctype = ensure_client().fetch_bom(resolved_bom_id)
            parsed = parse_bom_document(body, content_type=ctype)
    except (SystemGroupClientError, SystemGroupParseError, OSError) as exc:
        raise SystemGroupImportError(str(exc)) from exc

    if resolved_bom_id and not parsed.bom_id:
        parsed.bom_id = str(resolved_bom_id)
    if parent_pn and not parsed.parent_part_number:
        parsed.parent_part_number = parent_pn
    if parent_rev and not parsed.parent_revision:
        parsed.parent_revision = parent_rev

    # Nested child-first: resolve missing children via CRM BoM list before
    # writing the parent. Atomic so an unresolved dependency rolls back any
    # nested writes (and never leaves a partial parent BoM).
    def _do_import() -> ImportResult:
        eff_pn = parent_pn or (parsed.parent_part_number or "").strip() or None
        eff_rev = parent_rev or (parsed.parent_revision or "").strip() or None
        eff_parent = parent_part or (
            resolve_parent_part(organization, eff_pn) if eff_pn else None
        )
        needs_parent_material = False
        if eff_pn:
            if eff_parent is None:
                needs_parent_material = True
            else:
                target_rev = eff_rev or (
                    eff_parent.latest().revision
                    if eff_parent.latest() is not None
                    else "1"
                )
                if (
                    PartRevision.objects.filter(
                        part=eff_parent, revision=target_rev
                    ).first()
                    is None
                ):
                    needs_parent_material = True

        parent_mat = (material or "").strip() or None
        if parent_mat is None and eff_pn and nested_materials:
            submitted = (nested_materials.get(eff_pn) or "").strip()
            if submitted and submitted in set(organization.product_types_by_code().keys()):
                parent_mat = submitted

        unresolved_parent: UnresolvedNestedChild | None = None
        parent_warning: str | None = None
        if needs_parent_material and parent_mat is None and eff_pn:
            inferred_parent = infer_product_type_code_from_part_number(
                organization, eff_pn
            )
            if inferred_parent:
                parent_mat = inferred_parent
            elif (
                require_nested_material_selection
                and not dry_run
                and len(organization.product_type_codes(has_bom=True)) > 1
            ):
                unresolved_parent = UnresolvedNestedChild(
                    part_number=eff_pn,
                    revision=eff_rev or "1",
                    description=(
                        parsed.parent_description or parent_desc or ""
                    ).strip(),
                    bom_id=str(resolved_bom_id or ""),
                )
            else:
                fallback = first_product_type_code(organization, has_bom=True)
                parent_mat = fallback
                if fallback:
                    parent_warning = _(
                        "No material type rule matched parent '%(pn)s'; "
                        "defaulted to '%(mat)s'."
                    ) % {"pn": eff_pn, "mat": fallback}

        # Prefer an already-built client; otherwise try credentials when
        # nested resolution may need live list/fetch (no offline list).
        nested_client = client
        if (
            nested_client is None
            and not (list_html or list_json or list_path)
            and _missing_child_part_numbers(organization, parsed)
        ):
            try:
                nested_client = ensure_client()
            except SystemGroupImportError:
                nested_client = None

        try:
            nested = import_missing_child_boms(
                organization,
                parsed,
                client=nested_client,
                list_html=list_html,
                list_json=list_json,
                list_path=list_path,
                bom_documents=bom_documents,
                dry_run=dry_run,
                nested_materials=nested_materials,
                require_material_selection=require_nested_material_selection,
            )
        except NestedMaterialSelectionRequired as exc:
            if unresolved_parent is not None:
                seen = {unresolved_parent.part_number}
                combined = [unresolved_parent] + [
                    c for c in exc.children if c.part_number not in seen
                ]
                raise NestedMaterialSelectionRequired(combined) from exc
            raise
        if unresolved_parent is not None:
            raise NestedMaterialSelectionRequired([unresolved_parent])

        result = import_parsed_bom(
            organization,
            parsed,
            parent_part=parent_part,
            parent_part_number=parent_pn,
            parent_revision=parent_rev,
            existing_bom_action=existing_bom_action,
            material=parent_mat,
            dry_run=dry_run,
        )
        result.successes = nested.successes + result.successes
        result.warnings = (
            ([parent_warning] if parent_warning else [])
            + nested.warnings
            + result.warnings
        )
        # Nested errors already raised; keep parent errors as-is.
        return result

    if dry_run:
        result = _do_import()
    else:
        with transaction.atomic():
            result = _do_import()

    result.resolved_bom_id = resolved_bom_id
    if list_entry is not None:
        result.successes.insert(
            0,
            f"Resolved CRM BoM {list_entry.label()} from list.",
        )
    return result
