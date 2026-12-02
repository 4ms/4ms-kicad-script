"""KiCad PCB Editor action plugin: Silk Cleanup (toolbar button + Tools > External Plugins).

1. If any footprint shows more than its ref on silk (Value or other fields), or its ref is not on
   silk, a checklist pops up: ticked items are fixed so only the ref shows. Footprint artwork text
   (e.g. '-12V' on the Euro header) is not a field and is never touched.
2. Options dialog, then every visible silkscreen ref is placed next to its own part
   (see silk_cleanup.py for the rules). Selected footprints only, if any are selected;
   "Only move refs that overlap something" leaves already-clean refs where they are.
One Ctrl+Z undoes the whole run. Refs that could not be placed cleanly are listed and left selected.
"""
import os

import pcbnew

try:
    from . import silk_cleanup
except ImportError:  # loaded as a plain module
    import silk_cleanup

HERE = os.path.dirname(os.path.abspath(__file__))
UNDER_CHOICES = [("avoid", "Avoid"), ("prefer-not", "Prefer not (default)"), ("allow", "Allow")]


class _Options:
    def __init__(self):
        self.side = None
        self.size = 0.65
        self.min_size = 0.6
        self.large_size = None   # panel parts (jacks, pots, sliders, buttons); blank = same as the others
        self.keep_angle = False
        self.under = "prefer-not"
        self.only_fix = False


_last = _Options()


def _ask_fields(parent, fixes):
    """Checklist of field fixes. Returns the ticked ones, or None if the user cancelled the run."""
    import wx
    dlg = wx.Dialog(parent, title="Silk Cleanup: only refs on silk?", style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
    s = wx.BoxSizer(wx.VERTICAL)
    s.Add(wx.StaticText(dlg, label=(
        "These footprints show more than their ref on silk, or their ref is not on silk.\n"
        "Ticked items are fixed so only the ref shows. Untick anything that should stay.\n"
        "Footprint artwork text (e.g. -12V on the Euro header, + on caps) is not listed and is kept.")),
        0, wx.ALL, 8)
    lst = wx.CheckListBox(dlg, choices=[fx.label for fx in fixes], size=(620, min(420, 24 * len(fixes) + 10)))
    lst.SetFont(wx.Font(9, wx.FONTFAMILY_TELETYPE, wx.FONTSTYLE_NORMAL, wx.FONTWEIGHT_NORMAL))
    for i, fx in enumerate(fixes):
        lst.Check(i, fx.default)
    s.Add(lst, 1, wx.LEFT | wx.RIGHT | wx.EXPAND, 8)
    row = wx.BoxSizer(wx.HORIZONTAL)
    b_all, b_none = wx.Button(dlg, label="Tick all"), wx.Button(dlg, label="Tick none")
    b_all.Bind(wx.EVT_BUTTON, lambda e: [lst.Check(i, True) for i in range(len(fixes))])
    b_none.Bind(wx.EVT_BUTTON, lambda e: [lst.Check(i, False) for i in range(len(fixes))])
    row.Add(b_all, 0, wx.RIGHT, 6)
    row.Add(b_none, 0)
    s.Add(row, 0, wx.ALL, 8)
    btns = wx.StdDialogButtonSizer()
    ok = wx.Button(dlg, wx.ID_OK, "Apply ticked + continue")
    cancel = wx.Button(dlg, wx.ID_CANCEL, "Cancel run")
    btns.AddButton(ok)
    btns.AddButton(cancel)
    btns.Realize()
    s.Add(btns, 0, wx.ALL | wx.EXPAND, 8)
    dlg.SetSizerAndFit(s)
    res = dlg.ShowModal()
    chosen = [fixes[i] for i in range(len(fixes)) if lst.IsChecked(i)]
    dlg.Destroy()
    return chosen if res == wx.ID_OK else None


def _ask(parent, n_selected):
    import wx
    dlg = wx.Dialog(parent, title="Silk Cleanup")
    s = wx.BoxSizer(wx.VERTICAL)
    scope = "%d selected footprint(s)" % n_selected if n_selected else "all footprints"
    s.Add(wx.StaticText(dlg, label="Move the refs of: " + scope), 0, wx.ALL, 8)
    side = wx.RadioBox(dlg, label="Side", choices=["Both", "Front", "Back"], majorDimension=3)
    side.SetSelection({None: 0, "F": 1, "B": 2}[_last.side])
    s.Add(side, 0, wx.LEFT | wx.RIGHT | wx.EXPAND, 8)
    under = wx.RadioBox(dlg, label="Refs under other parts (e.g. between an op-amp's pins)",
                        choices=[c[1] for c in UNDER_CHOICES], majorDimension=3)
    under.SetSelection([c[0] for c in UNDER_CHOICES].index(_last.under))
    s.Add(under, 0, wx.ALL | wx.EXPAND, 8)
    g = wx.FlexGridSizer(3, 2, 6, 8)
    size = wx.TextCtrl(dlg, value="" if _last.size is None else str(_last.size))
    mins = wx.TextCtrl(dlg, value="" if _last.min_size is None else str(_last.min_size))
    g.Add(wx.StaticText(dlg, label="Text height, mm (blank = keep each ref's size)"), 0, wx.ALIGN_CENTER_VERTICAL)
    g.Add(size)
    g.Add(wx.StaticText(dlg, label="Shrink crowded refs down to, mm (blank = never)"), 0, wx.ALIGN_CENTER_VERTICAL)
    g.Add(mins)
    large = wx.TextCtrl(dlg, value="" if _last.large_size is None else str(_last.large_size))
    g.Add(wx.StaticText(dlg, label="Panel parts' text height, mm (jacks, pots, sliders; blank = same)"), 0, wx.ALIGN_CENTER_VERTICAL)
    g.Add(large)
    s.Add(g, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
    only = wx.CheckBox(dlg, label="Only move refs that overlap something (leave clean ones where they are)")
    only.SetValue(_last.only_fix)
    s.Add(only, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
    keep = wx.CheckBox(dlg, label="Keep each ref's current orientation (0 / 90)")
    keep.SetValue(_last.keep_angle)
    s.Add(keep, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
    s.Add(wx.StaticText(dlg, label="Never goes on pads. Silk over copper/vias is fine.\n"
                                   "Never shrinks under the board's min text height (Board Setup)."),
          0, wx.LEFT | wx.RIGHT, 8)
    s.Add(dlg.CreateStdDialogButtonSizer(wx.OK | wx.CANCEL), 0, wx.ALL | wx.EXPAND, 8)
    dlg.SetSizerAndFit(s)
    ok = dlg.ShowModal() == wx.ID_OK

    def num(ctrl):
        v = ctrl.GetValue().strip()
        return float(v) if v else None

    if ok:
        _last.side = {0: None, 1: "F", 2: "B"}[side.GetSelection()]
        _last.under = UNDER_CHOICES[under.GetSelection()][0]
        try:
            _last.size, _last.min_size, _last.large_size = num(size), num(mins), num(large)
        except ValueError:
            wx.MessageBox("Sizes must be numbers in mm (or blank).", "Silk Cleanup")
            ok = False
        _last.keep_angle = keep.GetValue()
        _last.only_fix = only.GetValue()
    dlg.Destroy()
    return ok


def _show(parent, lines):
    import wx
    dlg = wx.Dialog(parent, title="Silk Cleanup: result", style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
    s = wx.BoxSizer(wx.VERTICAL)
    txt = wx.TextCtrl(dlg, value="\n".join(lines), style=wx.TE_MULTILINE | wx.TE_READONLY, size=(560, 380))
    txt.SetFont(wx.Font(9, wx.FONTFAMILY_TELETYPE, wx.FONTSTYLE_NORMAL, wx.FONTWEIGHT_NORMAL))
    s.Add(txt, 1, wx.ALL | wx.EXPAND, 8)
    s.Add(wx.StaticText(dlg, label="Flagged refs are left selected. Ctrl+Z undoes the whole run."), 0, wx.LEFT | wx.RIGHT, 8)
    s.Add(dlg.CreateStdDialogButtonSizer(wx.OK), 0, wx.ALL | wx.EXPAND, 8)
    dlg.SetSizerAndFit(s)
    dlg.ShowModal()
    dlg.Destroy()


class SilkCleanupPlugin(pcbnew.ActionPlugin):
    def defaults(self):
        self.name = "Silk Cleanup"
        self.category = "4ms"
        self.description = "Show only refs on silk, then place each ref next to its own part, off pads and other refs"
        self.show_toolbar_button = True
        self.icon_file_name = os.path.join(HERE, "icon.png")
        self.dark_icon_file_name = os.path.join(HERE, "icon-dark.png")

    def Run(self):
        import wx
        board = pcbnew.GetBoard()
        parent = wx.FindWindowByName("PcbFrame") or None
        selected = [fp.GetReference() for fp in board.GetFootprints()
                    if fp.IsSelected() or fp.Reference().IsSelected()]

        fixes = silk_cleanup.field_fixes(board)
        if selected:
            fixes = [fx for fx in fixes if fx.fp.GetReference() in selected]
        done = []
        if fixes:
            chosen = _ask_fields(parent, fixes)
            if chosen is None:
                return
            for fx in chosen:
                fx.apply()
                done.append("  " + fx.label)

        if not _ask(parent, len(selected)):
            if done:
                _show(parent, ["Field changes applied (no refs moved):"] + done)
            return
        busy = wx.BusyInfo("Placing silkscreen refs...")
        try:
            placer = silk_cleanup.SilkCleanup(board, refs=selected or None, side=_last.side,
                                             keep_angle=_last.keep_angle, size=_last.size,
                                             min_size=_last.min_size, under=_last.under,
                                             only_fix=_last.only_fix, large_size=_last.large_size)
            lines, bad = placer.run()
        finally:
            del busy
        for fp in board.GetFootprints():
            fp.ClearSelected()
        for it in bad:
            it.text.SetSelected()
        if done:
            lines = lines + ["", "Field changes:"] + done
        _show(parent, lines)


SilkCleanupPlugin().register()
