# Actions Reference

This document lists all actions defined in `SCHEMA` in [gui_fast.py](../gui_fast.py), along with their required and optional fields, type constraints, and validation rules from `validate()`.

Each step in `steps` is a JSON object with a required `"action"` field and an optional `"comment"` string (may be empty). Instructions support up to 500 steps.

## Modes and shared types

- **Modes (`mode`)**:
  - `uia`: all actions except `click`.
  - `coord`: all actions, including `click` (physical mouse input via `SendInput`).
- **Variables (`var`)**: names matching `[A-Za-z0-9_]{1,64}`. Built-in variable `now` is initialized at run start (`YYYY-MM-DD HH:MM:SS`). Earlier steps define variables via `save_as`, plus implicit variables noted per action below.
- **Templates (`${var}`)**: expanded at runtime and checked against earlier steps at validation time on `value`, `equals`, `contains`, `not_contains`, `regex`, `startswith`, `starts_with`, `title_startswith`, `path`, and on `equals` / `contains` / `not_contains` / `regex` inside `click` `verify` items.
- **Element target (`target`)**: JSON object with at least one matching key:
  - `automation_id`: non-empty string
  - `name`: non-empty string
  - `class_name`: non-empty string
  - `control_type`: known control type name (`button`, `checkbox`, `combobox`, `document`, `edit`, `group`, `hyperlink`, `list`, `listitem`, `menu`, `menubar`, `menuitem`, `pane`, `radiobutton`, `tab`, `tabitem`, `text`, `tree`, `treeitem`, `window`) or integer `50000..50100`
  - Optional target modifiers: `fresh` (boolean; bypasses static element cache), `scope` (`"children"` or `"descendants"`, default `"descendants"`), `within` (nested `target` object, max nesting depth 3).
- **Text source (`source`)**: `"auto"` (default; reads `ValuePattern` if available, otherwise `CurrentName`), `"value"` (`ValuePattern` only), or `"name"` (`CurrentName` only).
- **Timeouts (`timeout`)**: finite number in seconds (range `[0, 300]`, except `launch` which uses `[0.1, 300]`). All waits are also bounded by the run's effective `deadline_sec`.
- **Click verification (`verify`)**: a single object or a list of 1..8 objects. Allowed keys per item: `target` (required `target`), `equals` (string), `contains` (non-empty string), `not_contains` (non-empty string), `regex` (valid regex string), `source` (`"auto"` / `"value"` / `"name"`). Every item must include a non-empty `equals` or `contains`.
- **Child guard (`max_children`)**: object with exact keys `{"target": <target>, "max": <int 0..1000>}`.

## Actions

### `launch`

Attach to an existing unique matching window (verifying process ownership) unless `always` is `true`, or start the executable and wait for a new unique window owned by the launched process.

- **Required**: none in `SCHEMA`, but either step `exe` or top-level `app.launch` must be provided.
- **Optional**:
  - `exe` (`string`, non-empty): executable to start (falls back to `app.launch`).
  - `args` (`list[string]`, max 50 items; items may be empty): command-line arguments.
  - `always` (`bool`, default `false`): always start a new process instead of attaching to an existing window.
  - `timeout` (`number [0.1, 300]`, default `app.launch_timeout` or `15`): seconds to wait for window creation and readiness.
  - `settle_ms` (`number [0, 10000]`): extra wait in milliseconds after starting a new process.
  - `ready` (`target`, falls back to `app.ready`): element that must appear before launch completes.

### `invoke`

Invoke a control via UIA `InvokePattern`.

- **Required**:
  - `target` (`target`): element to invoke.
- **Optional**:
  - `timeout` (`number [0, 300]`, default `5.0`): lookup timeout in seconds.
  - `optional` (`bool`, default `false`): if `true`, skip without error when the target is absent.

### `set_value`

Set a control's text via UIA `ValuePattern`.

- **Required**:
  - `target` (`target`): element to modify.
  - `value` (`string`, non-empty; supports `${var}`): text to set.
- **Optional**:
  - `timeout` (`number [0, 300]`, default `5.0`): lookup timeout in seconds.
  - `require_empty` (`bool`, default `false`): fail if the target already contains non-empty text.
  - `save_as` (`var`): save the expanded value to a variable.

### `expand`

Expand a control via UIA `ExpandCollapsePattern`.

- **Required**:
  - `target` (`target`): element to expand.
- **Optional**:
  - `timeout` (`number [0, 300]`, default `5.0`): lookup timeout in seconds.

### `collapse`

Collapse a control via UIA `ExpandCollapsePattern`.

- **Required**:
  - `target` (`target`): element to collapse.
- **Optional**:
  - `timeout` (`number [0, 300]`, default `5.0`): lookup timeout in seconds.

### `toggle`

Toggle a control via UIA `TogglePattern`.

- **Required**:
  - `target` (`target`): element to toggle.
- **Optional**:
  - `timeout` (`number [0, 300]`, default `5.0`): lookup timeout in seconds.

### `select`

Select an item via UIA `SelectionItemPattern`.

- **Required**:
  - `target` (`target`): element to select.
- **Optional**:
  - `timeout` (`number [0, 300]`, default `5.0`): lookup timeout in seconds.

### `focus`

Move keyboard focus to a control via UIA `SetFocus()`.

- **Required**:
  - `target` (`target`): element to focus.
- **Optional**:
  - `timeout` (`number [0, 300]`, default `5.0`): lookup timeout in seconds.

### `get_text`

Read text from a control.

- **Required**:
  - `target` (`target`): element to read.
- **Optional**:
  - `source` (`"auto" | "value" | "name"`, default `"auto"`): property to read.
  - `timeout` (`number [0, 300]`, default `5.0`): lookup timeout in seconds.
  - `save_as` (`var`): save the text to a variable.
  - `as_result` (`bool`, default `true`): copy the text to top-level `result_text`.

### `verify_text`

Poll a control's text until all specified comparisons pass, or fail on timeout.

- **Required**:
  - `target` (`target`): element to inspect.
  - At least one comparison key: `equals`, `contains`, `not_contains`, `regex`, or `equals_var`.
- **Optional**:
  - `source` (`"auto" | "value" | "name"`, default `"auto"`): property to read.
  - `timeout` (`number [0, 300]`, default `3.0`): polling timeout in seconds.
  - `as_result` (`bool`, default `false`): copy the matched text to top-level `result_text`.
  - `equals` (`string`, may be empty; supports `${var}`): exact match.
  - `contains` (`string`, non-empty; supports `${var}`): substring match.
  - `not_contains` (`string`, non-empty; supports `${var}`): forbidden substring.
  - `regex` (`string`, valid regex; supports `${var}`): regular expression search.
  - `equals_var` (`var`): exact match against an earlier variable (converted to string).

### `wait_text`

Wait for a control's text to satisfy all specified comparisons (same checks as `verify_text`, with a longer default timeout).

- **Required**:
  - `target` (`target`): element to inspect.
  - At least one comparison key: `equals`, `contains`, `not_contains`, `regex`, or `equals_var`.
- **Optional**:
  - `source` (`"auto" | "value" | "name"`, default `"auto"`): property to read.
  - `timeout` (`number [0, 300]`, default `10.0`): polling timeout in seconds.
  - `as_result` (`bool`, default `false`): copy the matched text to top-level `result_text`.
  - `equals` (`string`, may be empty; supports `${var}`): exact match.
  - `contains` (`string`, non-empty; supports `${var}`): substring match.
  - `not_contains` (`string`, non-empty; supports `${var}`): forbidden substring.
  - `regex` (`string`, valid regex; supports `${var}`): regular expression search.
  - `equals_var` (`var`): exact match against an earlier variable (converted to string).

### `wait_element`

Wait until a unique element matching `target` exists.

- **Required**:
  - `target` (`target`): element to wait for.
- **Optional**:
  - `timeout` (`number [0, 300]`, default `10.0`): wait timeout in seconds.

### `wait_gone`

Wait until a successful UIA lookup finds no elements matching `target`. UIA COM errors are retried and never treated as gone.

- **Required**:
  - `target` (`target`): element expected to disappear.
- **Optional**:
  - `timeout` (`number [0, 300]`, default `10.0`): wait timeout in seconds.

### `wait_window_title`

Wait until the bound window's title (`CurrentName`) satisfies all specified conditions.

- **Required**: none in `SCHEMA`, but at least one of `startswith`, `starts_with`, `contains`, or `equals` must be provided.
- **Optional**:
  - `startswith` (`string`, non-empty; supports `${var}`): required title prefix.
  - `starts_with` (`string`, non-empty; supports `${var}`): alias for `startswith`.
  - `contains` (`string`, non-empty; supports `${var}`): required title substring.
  - `equals` (`string`, non-empty; supports `${var}`): required exact title.
  - `timeout` (`number [0, 300]`, default `5.0`): wait timeout in seconds.

### `count_children`

Count direct children of `target` and save a RuntimeId snapshot as a baseline for `capture_new_child`.

- **Required**:
  - `target` (`target`): parent container element.
- **Optional**:
  - `timeout` (`number [0, 300]`, default `5.0`): lookup timeout in seconds.
  - `save_as` (`var`, default `"count"`): variable name for the count and snapshot.

### `capture_new_child`

Wait until exactly one new direct child not present in `baseline` appears inside the bound window and target process, and record its RuntimeId.

- **Required**:
  - `target` (`target`): parent container element.
  - `baseline` (`var`): snapshot variable created by an earlier `count_children` step.
  - `save_as` (`var`): variable name for the captured child's RuntimeId.
- **Optional**:
  - `timeout` (`number [0, 300]`, default `5.0`): wait timeout in seconds.

### `verify_tab_selected`

Verify that a tab captured by `capture_new_child` exists uniquely in `tab_list` and is currently selected (`SelectionItemPattern.CurrentIsSelected`).

- **Required**:
  - `tab_list` (`target`): tab container element.
  - `tab_var` (`var`): tab variable captured by an earlier `capture_new_child` step.
- **Optional**:
  - `timeout` (`number [0, 300]`, default `3.0`): wait timeout in seconds.

### `verify_count`

Wait until the direct child count of `target` matches an expected value.

- **Required**:
  - `target` (`target`): parent container element.
  - Exactly one of `equals` or `equals_var`.
- **Optional**:
  - `equals` (`int [0, 100000]`): expected direct child count.
  - `equals_var` (`var`): earlier variable holding the base count.
  - `offset` (`int [-1000, 1000]`, default `0`): integer added to `equals_var`.
  - `timeout` (`number [0, 300]`, default `5.0`): wait timeout in seconds.
  - `save_as` (`var`): save the verified count to a variable.

### `close_own_tab`

Close only the tab whose RuntimeId was captured by `capture_new_child`, by invoking the unique `CloseButton` control inside that tab. Sets variable `tabs_after` to the remaining tab count.

- **Required**:
  - `tab_list` (`target`): tab container element.
  - `tab_var` (`var`): tab variable captured by an earlier `capture_new_child` step.
- **Optional**:
  - `title_startswith` (`string`, non-empty; supports `${var}`): auxiliary guard requiring the bound window title to start with this prefix before closing.
  - `expect_count_var` (`var`): auxiliary guard requiring the tab count before close to equal `<var> + 1`.
  - `timeout` (`number [0, 300]`, default `5.0`): seconds to wait for the tab to disappear after invoking its close button.

### `verify_file`

Poll until a file exists, decodes with `encoding`, and matches the expected text (normalizing CRLF/CR to LF). Sets variable `file_match` (`true` or `false`).

- **Required**:
  - `path` (`string`, non-empty; supports `${var}`): file path to check.
  - Exactly one of `equals` or `equals_var`.
- **Optional**:
  - `equals` (`string`, may be empty; supports `${var}`): expected file content.
  - `equals_var` (`var`): earlier variable holding expected file content.
  - `encoding` (`string`, valid Python codec name, default `"utf-8-sig"`): text encoding.
  - `modified_after_start` (`bool`, default `false`): require file modification time to be at or after run start (1 s tolerance).
  - `as_result` (`bool`, default `false`): copy file content to top-level `result_text`.
  - `timeout` (`number [0, 300]`, default `10.0`): polling timeout in seconds.

### `close_window`

Close at most one bound window via UIA `WindowPattern.Close()` and wait until it closes or is no longer visible.

- **Required**: none.
- **Optional**:
  - `only_if_launched` (`bool`, default `true`): if `true`, only close a window launched by this run; if `false`, close the bound window.
  - `max_children` (`{target, max}`, `max` in `int [0, 1000]`): guard that leaves the window open (`closed: false`) if `target` has more than `max` direct children.
  - `timeout` (`number [0, 300]`, default `5.0`): seconds to wait for the window to close.

### `move_window`

Move the bound window via Win32 `SetWindowPos` without resizing or activating.

- **Required**: none in `SCHEMA`, but must provide either both `x` and `y` (absolute), or at least one of `dx` / `dy` (relative). Absolute and relative keys cannot be mixed.
- **Optional**:
  - `x` (`int [-20000, 20000]`): target X coordinate in physical pixels.
  - `y` (`int [-20000, 20000]`): target Y coordinate in physical pixels.
  - `dx` (`int [-10000, 10000]`): horizontal offset in physical pixels.
  - `dy` (`int [-10000, 10000]`): vertical offset in physical pixels.
  - `settle_ms` (`number [0, 5000]`, default `100`): settle wait after moving in milliseconds.

### `sleep`

Pause execution and re-check the run deadline.

- **Required**:
  - `ms` (`number [0, 60000]`): sleep duration in milliseconds (capped at remaining deadline).
- **Optional**: none.

### `click`

Perform a physical left mouse click via `SendInput` with fresh target resolution, geometry and hit-test checks, cumulative ledger limits, and mandatory post-click verification. **Only allowed in `mode: "coord"`.** Fails without clicking if `verify` is already satisfied before the click.

- **Required**:
  - `target` (`target`): element to click (always resolved fresh, never cached).
  - `verify` (`verify` object or list of 1..8 objects): post-click state check.
- **Optional**:
  - `max_retries` (`int [0, 10^9]`, default top-level `max_retries` or `2`): re-clicks when state is unchanged; clamped to hard max `2` (cumulative physical click cap `min(1 + max_retries, 3)`).
  - `verify_timeout` (`number [0.05, 10]`, default top-level `verify_timeout` or `0.4`): seconds to wait for `verify` after clicking.
  - `gap_ms` (`number [0, 2000]`, default top-level `click_gap_ms` or `30`): pause after `SendInput` in milliseconds.
