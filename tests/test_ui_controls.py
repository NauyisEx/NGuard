from __future__ import annotations

import unittest
from pathlib import Path


class ModernUiControlsContractTests(unittest.TestCase):
    def test_deferred_binary_settings_use_segmented_control(self) -> None:
        root = Path(__file__).resolve().parents[1]
        app = (root / "pages" / "console" / "app.js").read_text(encoding="utf-8")
        css = (root / "pages" / "console" / "index.html").read_text(encoding="utf-8")
        self.assertIn("function wrapBooleanChoice(control)", app)
        self.assertIn("field.appendChild(wrapBooleanChoice(control));", app)
        self.assertIn('item.appendChild(wrapBooleanChoice(cb));', app)
        # Only immediate list-row mutations use a real switch.
        self.assertIn('toggleCell.appendChild(wrapSwitch(cb));', app)
        self.assertIn(".boolean-choice", css)
        self.assertIn(".ui-field:has(> .boolean-choice)", css)
        self.assertIn(".ui-switch-track", css)

    def test_relay_deferred_controls_use_segmented_choice(self) -> None:
        root = Path(__file__).resolve().parents[1]
        relay = (root / "pages" / "console" / "relay.js").read_text(encoding="utf-8")
        self.assertIn("function wrapRelayBooleanChoice(control)", relay)
        for name in ("enabled", "textBox", "privateBox", "enabledBox", "deleteStats"):
            self.assertIn(f"wrapRelayBooleanChoice({name})", relay)

    def test_settings_page_uses_categorized_local_navigation(self) -> None:
        root = Path(__file__).resolve().parents[1]
        app = (root / "pages" / "console" / "app.js").read_text(encoding="utf-8")
        css = (root / "pages" / "console" / "index.html").read_text(encoding="utf-8")
        for label in ("运行与范围", "本地规则与 OCR", "模型与上下文", "处置与通知", "系统与维护"):
            self.assertIn(label, app)
        self.assertIn('class: "ui-settings-layout"', app)
        self.assertIn(".ui-local-nav", css)
        self.assertIn(".ui-settings-layout", css)
        self.assertIn("uiFieldGroup", app)

    def test_toolbars_are_compact_and_left_aligned(self) -> None:
        root = Path(__file__).resolve().parents[1]
        app = (root / "pages" / "console" / "app.js").read_text(encoding="utf-8")
        css = (root / "pages" / "console" / "index.html").read_text(encoding="utf-8")
        self.assertIn(".ui-toolbar { display:flex; align-items:center; justify-content:flex-start;", css)
        self.assertIn('var toolbarActions = el("div", { class: "ui-actions" });', app)
        self.assertIn("[newBtn, importBtn, exportJson, exportCsv].forEach(function (b) { toolbarActions.appendChild(b); });", app)

    def test_admin_audit_filter_grid_keeps_explicit_columns(self) -> None:
        root = Path(__file__).resolve().parents[1]
        css = (root / "pages" / "console" / "index.html").read_text(encoding="utf-8")
        # The shared .ui-filter-grid rule is declared later, so the audit layout
        # must outrank it instead of relying on source order.
        self.assertIn(".ui-filter-grid.admin-audit-filters { grid-template-columns:repeat(12,minmax(0,1fr));", css)
        self.assertIn(".ui-filter-grid.admin-audit-filters > .ui-span-3 { grid-column:span 3; }", css)
        self.assertIn(".ui-filter-grid.admin-audit-filters > .ui-span-6 { grid-column:span 6; }", css)
        self.assertIn(".admin-audit-group-filter { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr);", css)
        self.assertIn(".admin-audit-group-filter > input,.admin-audit-group-filter > select {", css)

    def test_form_layout_uses_single_column_stack_and_adjacent_boolean_control(self) -> None:
        root = Path(__file__).resolve().parents[1]
        css = (root / "pages" / "console" / "index.html").read_text(encoding="utf-8")
        app = (root / "pages" / "console" / "app.js").read_text(encoding="utf-8")
        self.assertIn(".ui-form-stack { display:grid; grid-template-columns:minmax(0,1fr)", css)
        self.assertIn(".ui-form-row { display:grid; grid-template-columns:repeat(var(--cols,2)", css)
        self.assertIn(".ui-field-group", css)
        self.assertIn("justify-content:flex-start; gap:12px; width:100%; max-width:var(--form-max)", css)
        self.assertNotIn('class: "ui-form-grid"', app)


if __name__ == "__main__":
    unittest.main()
