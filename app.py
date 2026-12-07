"""Application Windows du bot de trading : tableau de bord + démarrage / arrêt / STOP d'urgence.

Lancement : double-clic sur app.bat (ou `python app.py`).
L'application ne trade pas elle-même : elle lance run_bot.py et affiche ce qu'il écrit
(journal SQLite, data/status.json, data/bot.log).
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tkinter as tk
from datetime import datetime, timezone
from pathlib import Path
from tkinter import messagebox, ttk

import yaml

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)

BG, PANEL, FG, MUTED = "#101418", "#182028", "#e6edf3", "#8b98a5"
GREEN, RED, AMBER, BLUE = "#3fb950", "#f85149", "#d29922", "#58a6ff"
REFRESH_MS = 3000


def load_cfg() -> dict:
    p = ROOT / "config.yaml"
    return yaml.safe_load(p.read_text(encoding="utf-8")) if p.exists() else {}


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Bot de trading IA — compte papier")
        self.geometry("1180x760")
        self.minsize(980, 640)
        self.configure(bg=BG)
        self.proc: subprocess.Popen | None = None
        cfg = load_cfg()
        self.db_path = ROOT / cfg.get("journal", {}).get("sqlite_path", "data/journal.sqlite")
        self.log_path = ROOT / cfg.get("journal", {}).get("log_file", "data/bot.log")
        self.status_path = self.db_path.parent / "status.json"
        self.stop_file = ROOT / cfg.get("risk", {}).get("kill_switch_file", "STOP.txt")
        self.cfg = cfg
        self._style()
        self._build()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.refresh()

    # ------------------------------------------------------------------ interface
    def _style(self):
        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure(".", background=BG, foreground=FG, fieldbackground=PANEL, font=("Segoe UI", 10))
        st.configure("Treeview", background=PANEL, foreground=FG, rowheight=24, borderwidth=0)
        st.configure("Treeview.Heading", background=BG, foreground=MUTED, font=("Segoe UI", 9, "bold"))
        st.map("Treeview", background=[("selected", "#24313d")])
        st.configure("TNotebook", background=BG, borderwidth=0)
        st.configure("TNotebook.Tab", background=PANEL, foreground=MUTED, padding=(14, 6))
        st.map("TNotebook.Tab", background=[("selected", BG)], foreground=[("selected", FG)])

    def _btn(self, parent, text, color, cmd):
        b = tk.Button(parent, text=text, command=cmd, bg=color, fg="#0b0f13", activebackground=color,
                      relief="flat", font=("Segoe UI", 10, "bold"), padx=14, pady=6, cursor="hand2")
        b.pack(side="left", padx=(0, 8))
        return b

    def _tile(self, parent, label):
        f = tk.Frame(parent, bg=PANEL, padx=14, pady=10)
        f.pack(side="left", fill="x", expand=True, padx=(0, 10))
        tk.Label(f, text=label, bg=PANEL, fg=MUTED, font=("Segoe UI", 9)).pack(anchor="w")
        v = tk.Label(f, text="—", bg=PANEL, fg=FG, font=("Segoe UI", 18, "bold"))
        v.pack(anchor="w")
        sub = tk.Label(f, text="", bg=PANEL, fg=MUTED, font=("Segoe UI", 9))
        sub.pack(anchor="w")
        return v, sub

    def _build(self):
        top = tk.Frame(self, bg=BG, padx=16, pady=12)
        top.pack(fill="x")
        mode = self.cfg.get("mode", "?")
        dry = self.cfg.get("dry_run", False)
        badge = f"MODE {mode.upper()}" + (" · SANS ORDRES" if dry else "")
        tk.Label(top, text="Bot de trading IA", bg=BG, fg=FG, font=("Segoe UI", 16, "bold")).pack(side="left")
        tk.Label(top, text=badge, bg=AMBER if dry else BLUE, fg="#0b0f13", font=("Segoe UI", 9, "bold"),
                 padx=8, pady=2).pack(side="left", padx=12)
        self.state_lbl = tk.Label(top, text="", bg=BG, fg=MUTED, font=("Segoe UI", 10))
        self.state_lbl.pack(side="left", padx=8)

        bar = tk.Frame(self, bg=BG, padx=16)
        bar.pack(fill="x")
        self.start_btn = self._btn(bar, "▶  Démarrer", GREEN, self.start)
        self.quit_btn = self._btn(bar, "■  Arrêter le bot", "#c9d1d9", self.stop_soft)
        self.kill_btn = self._btn(bar, "⛔  STOP D'URGENCE", RED, self.kill)
        self.clear_btn = self._btn(bar, "Réarmer", "#6e7681", self.clear_kill)

        tiles = tk.Frame(self, bg=BG, padx=16, pady=12)
        tiles.pack(fill="x")
        self.t_equity = self._tile(tiles, "Capital (base de calcul du risque)")
        self.t_pnl = self._tile(tiles, "Résultat journalier")
        self.t_pos = self._tile(tiles, "Positions ouvertes")
        self.t_ai = self._tile(tiles, "Coût IA")

        self.chart = tk.Canvas(self, height=120, bg=PANEL, highlightthickness=0)
        self.chart.pack(fill="x", padx=16)

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=16, pady=12)
        self.dec_tree = self._tree(nb, "Décisions de l'IA",
                                   [("ts", "Heure", 140), ("sym", "Symbole", 70), ("act", "Action", 70),
                                    ("conf", "Confiance", 80), ("verdict", "Gestionnaire de risque", 220),
                                    ("why", "Raison donnée par l'IA", 520)])
        self.ord_tree = self._tree(nb, "Ordres",
                                   [("ts", "Heure", 140), ("sym", "Symbole", 70), ("act", "Sens", 60),
                                    ("units", "Unités", 80), ("entry", "Entrée", 90), ("sl", "Stop", 90),
                                    ("tp", "Objectif", 90), ("risk", "Risque €", 80), ("dry", "Envoyé", 70)])
        logf = tk.Frame(nb, bg=PANEL)
        self.log_txt = tk.Text(logf, bg=PANEL, fg=FG, insertbackground=FG, relief="flat",
                               font=("Consolas", 9), wrap="none")
        self.log_txt.pack(fill="both", expand=True)
        nb.add(logf, text="Journal technique")

    def _tree(self, nb, title, cols):
        f = tk.Frame(nb, bg=PANEL)
        tree = ttk.Treeview(f, columns=[c[0] for c in cols], show="headings")
        for key, label, w in cols:
            tree.heading(key, text=label)
            tree.column(key, width=w, anchor="w", stretch=key in ("why", "verdict"))
        sb = ttk.Scrollbar(f, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        tree.tag_configure("BUY", foreground=GREEN)
        tree.tag_configure("SELL", foreground=RED)
        tree.tag_configure("HOLD", foreground=MUTED)
        tree.tag_configure("CLOSE", foreground=AMBER)
        nb.add(f, text=title)
        return tree

    # ------------------------------------------------------------------ actions
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self):
        if self.running():
            return
        if self.stop_file.exists():
            messagebox.showwarning("STOP actif", "Le STOP d'urgence est actif. Cliquez sur « Réarmer » d'abord.")
            return
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        self.proc = subprocess.Popen([sys.executable, "run_bot.py"], cwd=ROOT, creationflags=flags,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop_soft(self):
        if self.running():
            self.proc.terminate()
            messagebox.showinfo("Bot arrêté", "Le bot est arrêté. Les stops et objectifs déjà placés restent actifs chez IBKR.")

    def kill(self):
        if not messagebox.askyesno("STOP d'urgence", "Fermer toutes les positions et arrêter le bot ?"):
            return
        self.stop_file.write_text("stop", encoding="utf-8")
        if not self.running():
            messagebox.showinfo("STOP", "Le bot ne tourne pas. Le STOP l'empêchera de redémarrer tant qu'il n'est pas réarmé.\n"
                                        "Vérifiez dans TWS qu'aucune position ne reste ouverte.")

    def clear_kill(self):
        self.stop_file.unlink(missing_ok=True)

    def on_close(self):
        if self.running() and not messagebox.askyesno("Quitter", "Le bot tourne. Quitter l'application l'arrête. Continuer ?"):
            return
        if self.running():
            self.proc.terminate()
        self.destroy()

    # ------------------------------------------------------------------ rafraîchissement
    def q(self, sql, args=()):
        if not self.db_path.exists():
            return []
        try:
            con = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=1)
            try:
                return con.execute(sql, args).fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            return []

    def refresh(self):
        try:
            self._refresh()
        finally:
            self.after(REFRESH_MS, self.refresh)

    def _refresh_status(self):
        try:
            status = json.loads(self.status_path.read_text(encoding="utf-8"))
            stamp = datetime.fromisoformat(status["ts"])
            if stamp.utcoffset() is None:
                raise ValueError("Fuseau manquant dans le relevé")
            stamp = stamp.astimezone(timezone.utc)
            equity = f"{status['equity_eur']:,.2f} €".replace(",", " ")
            day_start = f"début de journée {status['day_start_eur']:,.2f} €".replace(",", " ")
            pnl = status["day_pnl_eur"]
            pnl_text = f"{pnl:+.2f} €"
            trades = f"{status['trades_today']:d} transaction(s)\nRelevé {stamp:%d/%m/%Y %H:%M:%S} UTC"
            open_pos = {k: u for k, u in status.get("positions", {}).items() if u}
            positions = ", ".join(f"{k} {u:+,.0f}" for k, u in open_pos.items()) or "aucune"
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            for value, subtitle in (self.t_equity, self.t_pnl, self.t_pos):
                value.config(text="—", fg=FG)
                subtitle.config(text="")
            self.t_pnl[1].config(text="Relevé indisponible")
            return ""

        self.t_equity[0].config(text=equity)
        self.t_equity[1].config(text=day_start)
        self.t_pnl[0].config(text=pnl_text, fg=GREEN if pnl >= 0 else RED)
        self.t_pnl[1].config(text=trades)
        self.t_pos[0].config(text=str(len(open_pos)))
        self.t_pos[1].config(text=positions)
        return status.get("note", "")

    def _refresh(self):
        run = self.running()
        stop = self.stop_file.exists()
        note = self._refresh_status()
        txt = "● en marche" if run else "○ arrêté"
        if stop:
            txt += "  ·  STOP D'URGENCE ACTIF"
        if note:
            txt += f"  ·  {note}"
        self.state_lbl.config(text=txt, fg=RED if stop else (GREEN if run else MUTED))
        self.start_btn.config(state="disabled" if run else "normal")

        now = datetime.now(timezone.utc)
        day = self.q("SELECT COALESCE(SUM(cost_usd),0), COUNT(*) FROM api_costs WHERE ts LIKE ?", (now.strftime("%Y-%m-%d") + "%",))
        month = self.q("SELECT COALESCE(SUM(cost_usd),0) FROM api_costs WHERE ts LIKE ?", (now.strftime("%Y-%m") + "%",))
        if day:
            v, sub = self.t_ai
            budget = self.cfg.get("ai", {}).get("monthly_budget_usd", 0)
            v.config(text=f"{day[0][0]:.2f} $")
            sub.config(text=f"aujourd'hui ({day[0][1]} appels) · mois {month[0][0]:.2f} / {budget} $")

        self._fill(self.dec_tree, self.q(
            "SELECT ts, symbol, action, confidence, verdict, reasoning FROM decisions ORDER BY ts DESC LIMIT 200"),
            lambda r: (r[0][5:19].replace("T", " "), r[1], r[2], f"{r[3]:.2f}", r[4], r[5]), tag=2)
        self._fill(self.ord_tree, self.q(
            "SELECT ts, symbol, action, units, entry, sl, tp, risk_eur, dry_run FROM orders ORDER BY ts DESC LIMIT 200"),
            lambda r: (r[0][5:19].replace("T", " "), r[1], r[2], r[3], r[4], r[5], r[6], f"{r[7]:.2f}",
                       "non (test)" if r[8] else "oui"), tag=2)
        self._chart([r[0] for r in self.q("SELECT equity_eur FROM equity ORDER BY ts DESC LIMIT 500")][::-1])
        self._log()

    def _fill(self, tree, rows, fmt, tag):
        tree.delete(*tree.get_children())
        for r in rows:
            tree.insert("", "end", values=fmt(r), tags=(r[tag],))

    def _chart(self, values):
        c = self.chart
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        c.create_text(10, 10, anchor="nw", text="Capital du compte (journal)", fill=MUTED, font=("Segoe UI", 9))
        if len(values) < 2 or w < 50:
            return
        lo, hi = min(values), max(values)
        span = (hi - lo) or 1
        pts = []
        for i, v in enumerate(values):
            pts += [10 + i * (w - 20) / (len(values) - 1), h - 12 - (v - lo) / span * (h - 36)]
        c.create_line(*pts, fill=BLUE, width=2, smooth=True)
        c.create_text(w - 10, 10, anchor="ne", text=f"min {lo:,.2f} · max {hi:,.2f}".replace(",", " "),
                      fill=MUTED, font=("Segoe UI", 9))

    def _log(self):
        if not self.log_path.exists():
            return
        try:
            with open(self.log_path, "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 20000))
                tail = f.read().decode("utf-8", "replace").splitlines()[-150:]
        except OSError:
            return
        self.log_txt.delete("1.0", "end")
        self.log_txt.insert("end", "\n".join(tail))
        self.log_txt.see("end")


if __name__ == "__main__":
    App().mainloop()
