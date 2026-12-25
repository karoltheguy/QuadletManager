# Plan: split `api/routes.py` into per-area routers

Tracking issue: #625

## Context

`api/routes.py` is **2,297 lines** and holds 61 routes: 59 HTTP and 2 WebSocket. It covers
login and sessions, quadlet files, systemd actions, servers, users, themes, SSH keys,
snippets and log/terminal sockets. It is the only application file of this size, and the
most-changed Python file of the last six months (77 commits).

This is a maintainability problem, not a bug. The functions are mostly in good shape: only
`api_overview` is over the complexity limit of 10, at 14.

**Outcome:** `api/routes.py` becomes a short file that only includes the area routers.
URLs, responses and the OpenAPI schema do not change.

Line numbers below are from commit `0f6b48f`. Check them before use.

## Constraints

1. **The auth sweep can go blind while staying green.** With the pinned FastAPI 0.168.1,
   `include_router` no longer copies routes into the parent: the parent holds an
   `_IncludedRouter` object. `tests/test_api_auth_sweep.py` filters `router.routes` for
   `APIRoute`, so each moved route drops out of the check that it requires a login. It
   sweeps 53 routes today; with everything moved it would sweep 0 and still pass.
   `tests/test_login_throttle.py` also reads a `.routes` list and needs checking.
2. **Tests are tied to the module path.** 48 files under `tests/` import `api.routes` or
   name it in a patch, with 220 `api.routes.<name>` references. `get_db_connection` (69)
   and `pool` (49) lead. A patch must target the module where the handler looks the name up.
3. **Some module globals are reassigned at runtime:** `SESSION_SECRET`, `serializer`,
   `_session_duration_seconds` and `_log_level`. `from api.auth import serializer` would
   keep the value from import time, before `ensure_session_secret()` replaces it.
4. **Some tests read `routes.py` as text.**
   - `tests/test_brand_teal_contrast.py` finds the default theme colours by regex. It
     fails loudly when they move.
   - `tests/test_editor_content_transport.py` asserts that strings are *absent*. It keeps
     passing, checking nothing, once `fetch_file` moves.
5. **The lint gate names one file.** `tests/test_pylint_gate.py` lists `api/routes.py`, so
   new modules would escape it.

## Rules for every PR

- Move code without changing it. Fixes and renames go in separate PRs.
- **No re-exports from `api/routes.py`.** With one, a stale `patch("api.routes.pool")`
  succeeds but has no effect. Without one, it raises `AttributeError`.
- Move the tests' patches and imports in the same PR as the code.
- Routers may import the shared modules. Shared modules never import routers, and nothing
  except `main.py` and tests imports `api/routes.py`.
- Reach reassigned globals through their module (`auth.serializer`) or a function.
- Before moving a name, grep `tests/`, `scripts/` and `docs/` for it, including strings.

## Target layout

| Module | Contents |
|---|---|
| `api/routes.py` | Parent router and its `include_router` calls |
| `api/templating.py` | `templates`, `STYLESHEETS`, `asset_url`, `module_import_map` |
| `api/responses.py` | Shared response dicts and message constants, `_toast`, `_log_error_ref` |
| `api/auth.py` | `AuthRedirect`, session secret, cookies, session duration, role and user dependencies |
| `api/routers/__init__.py` | `ALL_ROUTERS`, the one list that `routes.py` and the auth sweep both use |
| `api/routers/themes.py` | Theme routes, default colours, contrast helpers, `load_active_theme`, `_ensure_default_theme` |
| `api/routers/snippets.py` | Snippet routes and their helpers |
| `api/routers/keys.py` | SSH key routes |
| `api/routers/users.py` | User management |
| `api/routers/servers.py` | Server settings, host key re-pinning, `/api/servers`, `/api/servers/options` |
| `api/routers/app_settings.py` | Session duration and log level routes, log level state |
| `api/routers/auth_pages.py` | Login, logout, change password, `login_throttle` |
| `api/routers/websockets.py` | `/ws/logs`, `/ws/exec`, `_authenticate_websocket` |
| `api/routers/overview.py` | Dashboard page, overview, health, activity, SSE events |
| `api/routers/units.py` | systemctl, pod actions, auto-update, image update |
| `api/routers/quadlets.py` | Tree, open, save, validate, create, delete, embed pages, `_spawn_background` |

`main.py` keeps importing `router` from `api.routes`. Its imports of `AuthRedirect` and the
startup loaders follow those names to their new modules.

## Sequence

One PR per step. Every step leaves the app releasable, so work can stop after any of them.

### Foundation

1. **Make the safety net location-independent.** No production code moves.
   - Make the auth sweep collect routes from a list of routers, for now just the existing one.
   - Add a completeness check: the swept routes, plus the few that are not under `/api` or
     `/embed/`, must equal the operations in `app.openapi()`, which does see included
     routers. A router missing from the list then fails the test.
   - Point the pylint gate at `api/`.
   - Make both text-reading tests search all Python files under `api/`.
2. **Extract `templating.py` and `responses.py`.** Update `scripts/capture_css_baseline.py`,
   which imports `STYLESHEETS`.
3. **Extract `auth.py`.** The riskiest foundation step, because of constraint 3. The tests
   for session secret, duration and revocation move with it.

### Routers

| Step | Router | Approx. lines moved | Note |
|---|---|---|---|
| 4 | `themes` | 310 | Self-contained. Creates `api/routers/` and `ALL_ROUTERS` |
| 5 | `snippets` | 60 | Smallest |
| 6 | `keys` | 85 | |
| 7 | `users` | 165 | |
| 8 | `servers` | 200 | |
| 9 | `app_settings` | 80 | Update the log level loader import in `main.py` |
| 10 | `auth_pages` | 145 | `tests/conftest.py` imports `login_throttle` for every test |
| 11 | `websockets` | 45 | `tests/test_origin_check.py` patches the stream functions |
| 12 | `overview` | 140 | Leave the `api_overview` complexity for a later PR |
| 13 | `units` | 225 | Heavily patched |
| 14 | `quadlets` | 325 | Most heavily patched, so last |

### Finish

15. **Update the docs:** `docs/ARCHITECTURE.md`, `docs/SUDO_PERMISSIONS.md` and
    `docs/TESTING_TODO.md` cite `api/routes.py`. Older files in `plans/` are history and
    stay as they are.

## Checks for each PR

- The full test suite passes, with `DEV_AUTO_LOGIN` unset.
- `app.openapi()` is identical before and after.
- The auth sweep covers the same number of routes as before (53 today).
- `grep` finds no leftover `api.routes.<moved name>`.

## Out of scope

- Changes to URLs, responses or permissions.
- Moving SQL out of the handlers into a service layer.
- Reducing the complexity of `api_overview`.

## Progress

- [ ] 1. Safety net
- [ ] 2. `templating.py` and `responses.py`
- [ ] 3. `auth.py`
- [ ] 4. `themes`
- [ ] 5. `snippets`
- [ ] 6. `keys`
- [ ] 7. `users`
- [ ] 8. `servers`
- [ ] 9. `app_settings`
- [ ] 10. `auth_pages`
- [ ] 11. `websockets`
- [ ] 12. `overview`
- [ ] 13. `units`
- [ ] 14. `quadlets`
- [ ] 15. Docs
