# Agents

## Conventional PR titles (release-please)

This repo uses release-please on `main`. Squash-merge uses the **PR title** as the commit subject, so the title must be a conventional commit:

```
<type>: <short description>
```

Required types:

| Type | When | Version bump |
| --- | --- | --- |
| `fix:` | Bug fix, typo, wrong behavior | patch |
| `feat:` | User-visible feature | minor |
| `chore:` | Tooling, deps, scripts with no user-facing change | none (unless configured) |
| `docs:` | Docs only | none |
| `ci:` | CI/workflow only | none |

Breaking change: add `!` after the type (`feat!: …`) or a `BREAKING CHANGE:` footer.

Examples:

- `fix: format order quantity with thousands separators`
- `feat: two-line material list primary cell`
- `chore: add one-time set_px_products_to_powder command`
- `ci: wire release-please for semver on main`
