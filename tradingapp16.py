import pandas as pd
import yfinance as yf
from lightweight_charts import Chart
import os, threading, time, json, requests, warnings
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog, filedialog
from datetime import datetime, timedelta
from tkcalendar import DateEntry 

warnings.simplefilter(action='ignore', category=FutureWarning)

# ================= CONFIGURATION =================
FILES = {
    'drawings': 'drawings.json', 'alerts': 'alerts.json', 
    'watchlists': 'watchlists.json', 'screeners': 'screeners.json', 
    'dashboards': 'dashboards.json'
}
TELEGRAM_TOKEN = "YOUR_BOT_TOKEN_HERE" 
TELEGRAM_CHAT_ID = "YOUR_CHAT_ID_HERE"
EMA_SETTINGS = {5: '#2962FF', 10: '#FF6D00', 20: '#00B8D4', 50: '#C51162', 100: '#6200EA', 200: '#FFFF00'}

# ================= GLOBAL STATE =================
ALERTS, SCREENERS, DASHBOARDS = [], [], []
cnt = {'alert': 1, 'scr': 1, 'dash': 1}
IS_MONITORING, AUTO_MONITOR = True, False
ALERT_LINES = []
SIDEBAR, CHART_REF = None, None

# ================= DATA ENGINE =================
def send_telegram(msg):
    if "YOUR_BOT" in TELEGRAM_TOKEN: return 
    def _s():
        try: requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage", data={"chat_id": TELEGRAM_CHAT_ID, "text": msg, "parse_mode": "HTML"}, timeout=5)
        except: pass
    threading.Thread(target=_s, daemon=True).start()

def fetch_data(ticker, interval):
    # Exact mapping to Yahoo Finance API requirements
    p_map = {
        '1m': '5d',   # Max 5-7 days for 1m
        '5m': '60d',  # Max 60 days for 5m
        '1H': '730d', # Max 730 days for 1h
        '1D': 'max', '1W': 'max', '1M': 'max'
    }
    i_map = {
        '1m': '1m', '5m': '5m', '1H': '1h', 
        '1D': '1d', '1W': '1wk', '1M': '1mo' # Fixed: Explicit yfinance intervals
    }
    
    req_p = p_map.get(interval, 'max')
    req_i = i_map.get(interval, '1d')

    for _ in range(2):
        try:
            df = yf.download(ticker, period=req_p, interval=req_i, progress=False, timeout=10, threads=False)
            if df.empty: time.sleep(0.2); continue
            
            if isinstance(df.columns, pd.MultiIndex): df.columns = df.columns.get_level_values(0)
            df = df.reset_index()
            df.columns = [str(c).lower().strip() for c in df.columns]
            df = df.loc[:, ~df.columns.duplicated()]
            
            col = 'date' if 'date' in df.columns else 'datetime'
            if col not in df.columns: return None
            
            # Standardize Time Format based on interval
            if interval in ['1D', '1W', '1M']:
                fmt = '%Y-%m-%d'
            else:
                fmt = '%Y-%m-%d %H:%M:%S'
                
            df['time'] = df[col].dt.strftime(fmt)
            df['ts'] = df[col].astype('int64') // 10**9
            df = df.drop(columns=[col]).sort_values('time')
            
            if 'close' in df.columns:
                df['close'] = pd.to_numeric(df['close'], errors='coerce')
                for p in EMA_SETTINGS: df[f'EMA_{p}'] = df['close'].ewm(span=p, adjust=False).mean()
            return df
        except: time.sleep(0.2)
    return None

def pad_future(df):
    if df is None or df.empty: return df
    try:
        # Only pad Daily/Weekly/Monthly data to avoid breaking intraday gaps
        if len(str(df.iloc[-1]['time'])) > 10: return df
        
        last = datetime.strptime(df.iloc[-1]['time'], '%Y-%m-%d')
        fut = pd.date_range(start=last + timedelta(days=1), periods=60, freq='B')
        f_df = pd.DataFrame({'time': fut.strftime('%Y-%m-%d'), 'ts': fut.astype('int64') // 10**9})
        return pd.concat([df, f_df], ignore_index=True)
    except: return df

def get_coords(df, d_str, p_type):
    # Robust: Find exact date OR nearest previous date
    try:
        mask = df['time'] <= d_str
        if not mask.any(): return (None, None, None)
        row = df.loc[mask].iloc[-1] # Last matching row
        return (int(row['ts']), float(row.get(p_type.lower())), row['time'])
    except: return (None, None, None)

def project(t1, p1, t2, p2, tgt_t):
    if t2 == t1: return p1
    return p1 + ((p2 - p1) / (t2 - t1)) * (tgt_t - t1)
# ================= CHART VISUALS =================
def update_chart(sym, interval):
    def worker():
        global ALERT_LINES
        if not CHART_REF: return
        CHART_REF.active_symbol = sym
        CHART_REF.watermark(sym)
        
        raw = fetch_data(sym, interval)
        if raw is None: return
        padded = pad_future(raw)
        CHART_REF.current_df = padded
        CHART_REF.set(padded, keep_drawings=True)
        
        # Draw EMAs
        mask = padded['close'].notna()
        for p in EMA_SETTINGS:
            l = CHART_REF.ema_lines[p]
            if f'EMA_{p}' in padded.columns and CHART_REF.topbar[f'ema_{p}'].value.endswith('On'):
                 l.set(padded.loc[mask, ['time', f'EMA_{p}']].rename(columns={f'EMA_{p}': f'EMA {p}'}))
            else: l.set(pd.DataFrame({'time':[], f'EMA {p}':[]}))

        # --- FIX: PERSISTENT TRENDLINE DRAWING ---
        for l in ALERT_LINES: 
            try: l.delete()
            except: pass
        ALERT_LINES.clear()

        # Iterate through ALL trendline alerts for this symbol
        active_tls = [a for a in ALERTS if a['symbol'] == sym and a['type'] == 'Trendline' and a['status'] == 'ACTIVE']
        
        for a in active_tls:
            # We recalculate coords from the stored DATES (tl_d1, tl_d2) 
            # to ensure they match the current timeframe's data points
            if 'tl_d1' in a and 'tl_d2' in a:
                ts1, p1, _ = get_coords(padded, a['tl_d1'], 'Low')
                ts2, p2, _ = get_coords(padded, a['tl_d2'], 'Low')
                
                if ts1 and ts2:
                    d_end_s, d_end_ts = a['tl_d2'], ts2
                    
                    # Infinite Extension
                    if int(a.get('extend', 0)) > 0:
                        last_row = padded.iloc[-1]
                        d_end_s, d_end_ts = last_row['time'], last_row['ts']
                    
                    d_end_p = project(ts1, p1, ts2, p2, d_end_ts)
                    
                    try:
                        col = '#4CAF50' if a.get('tl_type') == 'Up' else '#F44336'
                        # Try drawing with colors
                        try:
                            l = CHART_REF.trend_line(a['tl_d1'], p1, d_end_s, d_end_p, round=True, color=col, width=2)
                        except:
                            l = CHART_REF.trend_line(a['tl_d1'], p1, d_end_s, d_end_p, round=True)
                        ALERT_LINES.append(l)
                    except Exception as e: print(f"TL Draw Err: {e}")

        try: CHART_REF.toolbox.load_drawings(sym)
        except: pass
        
    threading.Thread(target=worker, daemon=True).start()

# ================= GUI SYSTEM =================
class Sidebar(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Trading Panel"); self.geometry(f"380x{self.winfo_screenheight()-80}+0+0")
        self.protocol("WM_DELETE_WINDOW", self.shutdown)
        self.wl_data = json.load(open(FILES['watchlists'])) if os.path.exists(FILES['watchlists']) else {"Default": ["RELIANCE.NS"]}
        self.curr_list = next(iter(self.wl_data))
        self.sort_col = None; self.sort_desc = False
        self.setup_ui()
        
    def shutdown(self):
        global IS_MONITORING; IS_MONITORING = False; self.destroy(); os._exit(0)
    def save(self, f, d): json.dump(d, open(f, 'w'), indent=4)

    def setup_ui(self):
        for w in self.winfo_children(): w.destroy()
        style = ttk.Style(); style.theme_use('clam')
        style.configure("TNotebook.Tab", font=('Segoe UI', 10, 'bold'), padding=[8, 5])
        nb = ttk.Notebook(self); nb.pack(fill='both', expand=True)
        self.tabs = {k: tk.Frame(nb, bg='white') for k in ['Watchlist', 'Alerts', 'Screener', 'Dash']}
        for k, v in self.tabs.items(): nb.add(v, text=k)
        self.build_wl(); self.build_al(); self.build_scr(); self.build_dash()

    def sort_tree(self, tree, col, data_list):
        if self.sort_col == col: self.sort_desc = not self.sort_desc
        else: self.sort_col = col; self.sort_desc = False
        key_map = {'Name':'name','Symbol':'symbol','Category':'category','Status':'status','Watchlist':'watchlist'}
        k = key_map.get(col, 'name')
        data_list.sort(key=lambda x: str(x.get(k, '')).lower(), reverse=self.sort_desc)
        if data_list is ALERTS: self.ref_al()
        elif data_list is SCREENERS: self.ref_scr()
        elif data_list is DASHBOARDS: self.ref_dash()

    # --- WATCHLIST UI ---
    def build_wl(self):
        p = self.tabs['Watchlist']
        f = tk.Frame(p, bg='#f0f0f0', pady=8); f.pack(fill='x')
        self.v_wl = tk.StringVar(value=self.curr_list)
        cb = ttk.Combobox(f, textvariable=self.v_wl, values=list(self.wl_data.keys()), width=14, state='readonly')
        cb.pack(side='left', padx=5); cb.bind("<<ComboboxSelected>>", lambda e: self.ref_wl())
        for t, c, bg in [('✎', self.ren_wl, '#BBDEFB'), ('🗑', self.del_wl, '#FFCDD2'), ('+', self.add_wl, '#e0e0e0')]:
            tk.Button(f, text=t, command=c, width=3, bg=bg, relief='flat').pack(side='right', padx=2)
            
        f2 = tk.Frame(p, pady=5, bg='white'); f2.pack(fill='x')
        self.ent_sym = tk.Entry(f2, font=('Consolas', 11), bg='#fff', relief='solid', bd=1)
        self.ent_sym.pack(side='left', fill='x', expand=True, padx=5)
        self.ent_sym.bind('<Return>', lambda e: self.add_sym())
        tk.Button(f2, text='Add', command=self.add_sym, bg='#4CAF50', fg='white').pack(side='right', padx=5)
        
        self.lb = tk.Listbox(p, font=('Segoe UI', 11), selectmode=tk.EXTENDED, bd=0)
        self.lb.pack(fill='both', expand=True, padx=5, pady=5)
        self.lb.bind('<<ListboxSelect>>', lambda e: update_chart(self.lb.get(self.lb.curselection()[0]).strip(), CHART_REF.topbar['interval'].value) if self.lb.curselection() else None)
        
        f3 = tk.Frame(p, padx=5, pady=5, bg='white'); f3.pack(fill='x')
        tk.Button(f3, text='📂 Import', command=self.imp_wl, bg='#f0f0f0').pack(side='left', fill='x', expand=True, padx=2)
        tk.Button(f3, text='🗑 Remove', command=self.del_sym, bg='#FFCDD2').pack(side='right', fill='x', expand=True, padx=2)
        self.ref_wl()

    def ref_wl(self):
        self.curr_list = self.v_wl.get(); self.lb.delete(0, 'end')
        if self.curr_list in self.wl_data:
            for s in self.wl_data[self.curr_list]: self.lb.insert('end', f" {s}")
    def add_wl(self):
        n = simpledialog.askstring("New", "Name:", parent=self)
        if n: self.wl_data[n] = []; self.curr_list = n; self.save(FILES['watchlists'], self.wl_data); self.setup_ui()
    def ren_wl(self):
        n = simpledialog.askstring("Rename", "Name:", parent=self)
        if n and n not in self.wl_data: self.wl_data[n] = self.wl_data.pop(self.curr_list); self.curr_list = n; self.save(FILES['watchlists'], self.wl_data); self.setup_ui()
    def del_wl(self):
        if len(self.wl_data)>1: del self.wl_data[self.curr_list]; self.curr_list = next(iter(self.wl_data)); self.save(FILES['watchlists'], self.wl_data); self.setup_ui()
    def add_sym(self):
        s = self.ent_sym.get().upper().strip()
        if s: 
            if not s.endswith(('.NS','.BO')): s+='.NS'
            if s not in self.wl_data[self.curr_list]: self.wl_data[self.curr_list].append(s); self.save(FILES['watchlists'], self.wl_data); self.ref_wl(); self.ent_sym.delete(0,'end')
    def del_sym(self):
        for i in reversed(self.lb.curselection()): self.wl_data[self.curr_list].remove(self.lb.get(i).strip())
        self.save(FILES['watchlists'], self.wl_data); self.ref_wl()
    def imp_wl(self):
        path = filedialog.askopenfilename()
        if path:
            try:
                df = pd.read_csv(path) if path.endswith('.csv') else pd.read_excel(path)
                c = df.columns[0]
                for s in df[c].dropna().astype(str).str.upper().str.strip():
                    if not s.endswith(('.NS','.BO')): s+='.NS'
                    if s not in self.wl_data[self.curr_list]: self.wl_data[self.curr_list].append(s)
                self.save(FILES['watchlists'], self.wl_data); self.ref_wl()
            except: pass
    # --- ALERTS TAB ---
    def build_al(self):
        p = self.tabs['Alerts']
        f = tk.Frame(p, bg='#f8f9fa', pady=8); f.pack(fill='x')
        tk.Button(f, text="⚡ Check Now", command=self.manual_check_gui, bg='#FF9800', fg='white').pack(side='left', padx=5)
        self.v_auto = tk.BooleanVar(value=AUTO_MONITOR)
        def tog(): global AUTO_MONITOR; AUTO_MONITOR = self.v_auto.get(); self.lbl_st.config(text="Live: ON" if AUTO_MONITOR else "Live: OFF", fg='green' if AUTO_MONITOR else 'red')
        tk.Checkbutton(f, text="Auto", variable=self.v_auto, command=tog, bg='#f8f9fa').pack(side='left')
        self.lbl_st = tk.Label(f, text="Live: OFF", fg='red', bg='#f8f9fa', width=8); self.lbl_st.pack(side='left')
        
        f_list = tk.Frame(p, bg='white'); f_list.pack(fill='both', expand=True, padx=5)
        tk.Button(f_list, text="➕ New Alert", command=lambda: self.cfg_al(), bg='#4CAF50', fg='white', font=('Bold', 9)).pack(fill='x', pady=5)
        
        cols = ('Name', 'Symbol', 'Category', 'Status')
        self.tr_al = ttk.Treeview(f_list, columns=cols, show='headings', height=15)
        for c, w in zip(cols, [80, 70, 60, 60]): 
            self.tr_al.heading(c, text=c, command=lambda _c=c: self.sort_tree(self.tr_al, _c, ALERTS))
            self.tr_al.column(c, width=w)
        self.tr_al.pack(fill='both', expand=True)
        self.tr_al.bind("<Double-1>", lambda e: self.cfg_al(int(self.tr_al.selection()[0])) if self.tr_al.selection() else None)
        
        tk.Button(f_list, text="🗑 Delete Alert", command=self.del_al, bg='#FFCDD2').pack(fill='x', pady=5)
        self.ref_al()

    def ref_al(self):
        self.tr_al.delete(*self.tr_al.get_children())
        for a in ALERTS: self.tr_al.insert('','end',values=(a['name'], a['symbol'], a.get('category','-'), a['status']), iid=str(a['id']))

    def manual_check_gui(self):
        win = tk.Toplevel(self); win.title("Checking Alerts..."); win.geometry("300x120")
        lbl = tk.Label(win, text="Initializing...", font=("Bold", 10)); lbl.pack(pady=20)
        pb = ttk.Progressbar(win, length=250, mode='determinate'); pb.pack(pady=5)
        
        def _run():
            active = [a for a in ALERTS if a['status'] == 'ACTIVE']
            total = len(active)
            fired = 0
            for i, a in enumerate(active, 1):
                try: win.after(0, lambda v=i, t=a['symbol']: [lbl.config(text=f"Checking {v}/{total}: {t}"), pb.configure(value=(v/total)*100)])
                except: pass
                try:
                    df = fetch_data(a['symbol'], '1m')
                    if df is not None:
                        curr = df.iloc[-1]['close']
                        tgt, trig = 0.0, False
                        if a['type'] == 'Price': tgt = a['value']; trig = curr > tgt if a['dir']=='Above' else curr < tgt
                        elif a['type'] == 'EMA': tgt = df.iloc[-1].get(f"EMA_{int(a['value'])}", 0); trig = curr > tgt if a['dir']=='Above' else curr < tgt
                        elif a['type'] == 'Trendline' and 'tl_p1_ts' in a:
                            tgt = project(a['tl_p1_ts'], a['tl_p1_val'], a['tl_p2_ts'], a['tl_p2_val'], df.iloc[-1]['ts'])
                            trig = curr < tgt if a.get('tl_type')=='Up' else curr > tgt
                        if trig:
                            a['status'] = '🔥 FIRED'; fired += 1
                            send_telegram(f"ALERT: {a['name']} | {a['symbol']} | {curr:.2f}")
                            with open(FILES['alerts'], 'w') as f: json.dump(ALERTS, f, indent=4)
                except: pass
            win.after(0, win.destroy)
            win.after(0, lambda: [self.ref_al(), messagebox.showinfo("Report", f"Checked {total} alerts.\nFired: {fired}")])
        threading.Thread(target=_run, daemon=True).start()

    def cfg_al(self, aid=None):
        if not CHART_REF: return
        w = tk.Toplevel(self); w.geometry("350x680"); w.title("Alert Config")
        ex = next((x for x in ALERTS if x['id'] == aid), None) if aid else None
        
        vn = tk.StringVar(value=ex['name'] if ex else f"Alert {cnt['alert']}")
        vc = tk.StringVar(value=ex.get('category','Gen') if ex else "Gen")
        vm = tk.StringVar(value=ex.get('msg','') if ex else "")
        vs = tk.StringVar(value=ex['symbol'] if ex else CHART_REF.active_symbol)
        vt = tk.StringVar(value=ex.get('type','Price') if ex else "Price")
        vd = tk.StringVar(value=ex.get('dir','Above') if ex else "Above")
        vv = tk.StringVar(value=str(ex.get('value',0)) if ex else "0")
        v_tl_type = tk.StringVar(value=ex.get('tl_type', 'Up') if ex else "Up")
        
        tk.Label(w, text="Name", font=("Bold",9)).pack(pady=(5,0)); tk.Entry(w, textvariable=vn).pack()
        tk.Label(w, text="Category", font=("Bold",9)).pack(pady=(5,0))
        cats = sorted(list(set([a.get('category','Gen') for a in ALERTS] + ['Gen'])))
        ttk.Combobox(w, textvariable=vc, values=cats).pack()
        tk.Label(w, text="Note", fg='#2962FF').pack(pady=(5,0)); tk.Entry(w, textvariable=vm).pack()
        tk.Label(w, text="Symbol").pack(); tk.Entry(w, textvariable=vs).pack()
        
        # --- TYPE SELECTION WITH DYNAMIC TOGGLE ---
        tk.Label(w, text="Type").pack()
        cb_type = ttk.Combobox(w, textvariable=vt, values=["Price", "EMA", "Trendline"])
        cb_type.pack()
        
        tk.Label(w, text="Condition").pack(); ttk.Combobox(w, textvariable=vd, values=["Above", "Below"]).pack()
        tk.Label(w, text="Value").pack(); tk.Entry(w, textvariable=vv).pack()
        
        # Trendline Frame (Initially Hidden or Shown)
        f_tl = tk.Frame(w, pady=10, bd=1, relief='groove')
        tk.Label(f_tl, text="Trendline Settings", fg='#673AB7', font=("Bold",9)).pack()
        tk.Label(f_tl, text="Direction").pack(); ttk.Combobox(f_tl, textvariable=v_tl_type, values=["Up", "Down"]).pack()
        tk.Label(f_tl, text="Start").pack(); d1=DateEntry(f_tl); d1.pack()
        tk.Label(f_tl, text="End").pack(); d2=DateEntry(f_tl); d2.pack()

        # Pre-fill dates
        if ex:
            if 'tl_d1' in ex: 
                try: d1.set_date(datetime.strptime(ex['tl_d1'], '%Y-%m-%d'))
                except: pass
            if 'tl_d2' in ex:
                try: d2.set_date(datetime.strptime(ex['tl_d2'], '%Y-%m-%d'))
                except: pass

        # FIX: Dynamic Visibility Logic
        def toggle_tl_settings(e=None):
            if vt.get() == "Trendline": f_tl.pack(fill='x', padx=10, pady=10)
            else: f_tl.pack_forget()
        
        cb_type.bind("<<ComboboxSelected>>", toggle_tl_settings)
        toggle_tl_settings() # Check initial state

        def save():
            global cnt
            d = {'id': aid if aid else cnt['alert'], 'name': vn.get(), 'category': vc.get(), 'msg': vm.get(),
                 'symbol': vs.get(), 'type': vt.get(), 'dir': vd.get(), 'status': 'ACTIVE', 'tl_type': v_tl_type.get()}
            try: d['value'] = float(vv.get())
            except: d['value'] = 0
            
            if vt.get() == "Trendline":
                ts1, p1, _ = get_coords(CHART_REF.current_df, d1.get_date().strftime('%Y-%m-%d'), 'Low')
                ts2, p2, _ = get_coords(CHART_REF.current_df, d2.get_date().strftime('%Y-%m-%d'), 'Low')
                if ts1 and ts2:
                    d.update({'tl_p1_ts':ts1, 'tl_p1_val':p1, 'tl_d1':d1.get_date().strftime('%Y-%m-%d'), 
                              'tl_p2_ts':ts2, 'tl_p2_val':p2, 'tl_d2':d2.get_date().strftime('%Y-%m-%d'), 'extend':0})
                else: return messagebox.showerror("Error", "Could not find price data for dates.")
            
            if ex: ex.update(d)
            else: ALERTS.append(d); cnt['alert'] += 1
            self.save(FILES['alerts'], ALERTS); self.ref_al(); update_chart(vs.get(), '1D'); w.destroy()
        tk.Button(w, text="✅ SAVE ALERT", command=save, bg='#4CAF50', fg='white').pack(pady=10)

    def del_al(self):
        if self.tr_al.selection():
            global ALERTS; ALERTS = [x for x in ALERTS if str(x['id']) != self.tr_al.selection()[0]]
            self.save(FILES['alerts'], ALERTS); self.ref_al()

    # --- SCREENER TAB ---
    def build_scr(self):
        p = self.tabs['Screener']
        f_top = tk.Frame(p, pady=5); f_top.pack(fill='x', padx=5)
        tk.Button(f_top, text="➕ New Screener", command=lambda: self.cfg_scr(), bg='#673AB7', fg='white', font=('Bold', 9)).pack(fill='x')
        cols = ('Name', 'Watchlist', 'Condition')
        self.tr_scr = ttk.Treeview(p, columns=cols, show='headings'); self.tr_scr.pack(fill='both', expand=True, padx=5)
        for c, w in zip(cols, [80, 80, 120]): self.tr_scr.heading(c, text=c, command=lambda _c=c: self.sort_tree(self.tr_scr, _c, SCREENERS)); self.tr_scr.column(c, width=w)
        self.tr_scr.bind("<Double-1>", lambda e: self.cfg_scr(int(self.tr_scr.selection()[0])) if self.tr_scr.selection() else None)
        f_bot = tk.Frame(p, pady=5); f_bot.pack(fill='x', padx=5)
        tk.Button(f_bot, text="▶ RUN SCAN", command=self.run_scr, bg='#4CAF50', fg='white').pack(side='left', fill='x', expand=True)
        tk.Button(f_bot, text="Delete", command=self.del_scr, bg='#FFCDD2').pack(side='right', fill='x', expand=True)
        self.ref_scr()

    def ref_scr(self):
        self.tr_scr.delete(*self.tr_scr.get_children())
        for s in SCREENERS: self.tr_scr.insert('','end',values=(s['name'], s['watchlist'], f"{s.get('tl_type')}-TL" if s['type']=="Trendline" else f"{s['type']} {s['value']}"), iid=str(s['id']))

    def cfg_scr(self, sid=None):
        w = tk.Toplevel(self); w.geometry("300x450")
        ex = next((x for x in SCREENERS if x['id']==sid), None)
        vn, vw = tk.StringVar(value=ex['name'] if ex else f"Scan {cnt['scr']}"), tk.StringVar(value=ex['watchlist'] if ex else list(self.wl_data.keys())[0])
        vt, vd, vv = tk.StringVar(value=ex.get('type','Price') if ex else "Price"), tk.StringVar(value=ex.get('dir','Above') if ex else "Above"), tk.StringVar(value=str(ex.get('value',0)) if ex else "0")
        v_tl = tk.StringVar(value=ex.get('tl_type','Up') if ex else "Up")
        
        tk.Label(w, text="Name").pack(); tk.Entry(w, textvariable=vn).pack()
        tk.Label(w, text="Watchlist").pack(); ttk.Combobox(w, textvariable=vw, values=list(self.wl_data.keys())).pack()
        tk.Label(w, text="Metric").pack(); 
        f_o = tk.Frame(w, bd=1, relief='groove'); f_o.pack(fill='x', padx=10)
        def upd(*a):
            for c in f_o.winfo_children(): c.destroy()
            if vt.get()=="Trendline":
                tk.Label(f_o, text="Trendline Type", fg="blue").pack(); ttk.Combobox(f_o, textvariable=v_tl, values=["Up", "Down"]).pack()
            else:
                tk.Label(f_o, text="Condition").pack(); ttk.Combobox(f_o, textvariable=vd, values=["Above", "Below"]).pack()
                tk.Label(f_o, text="Value").pack(); tk.Entry(f_o, textvariable=vv).pack()
        cb = ttk.Combobox(w, textvariable=vt, values=["Price", "EMA", "Trendline"]); cb.pack(); cb.bind("<<ComboboxSelected>>", upd); upd()
        def save():
            global cnt
            d = {'id': sid if sid else cnt['scr'], 'name': vn.get(), 'watchlist': vw.get(), 'type': vt.get(), 'dir': vd.get(), 'value': float(vv.get() or 0), 'tl_type': v_tl.get()}
            if ex: ex.update(d)
            else: SCREENERS.append(d); cnt['scr'] += 1
            self.save(FILES['screeners'], SCREENERS); self.ref_scr(); w.destroy()
        tk.Button(w, text="SAVE", command=save).pack(pady=10)

    def del_scr(self):
        if self.tr_scr.selection():
            global SCREENERS; SCREENERS = [x for x in SCREENERS if str(x['id']) != self.tr_scr.selection()[0]]
            self.save(FILES['screeners'], SCREENERS); self.ref_scr()
    def run_scr(self):
        if not self.tr_scr.selection(): return
        scr = next((x for x in SCREENERS if str(x['id']) == self.tr_scr.selection()[0]), None)
        if scr['type'] == 'Trendline':
            wl = self.wl_data.get(scr['watchlist'], [])
            acts, trigs = [], []
            for s in wl:
                matches = [a for a in ALERTS if a['symbol']==s and a['type']=='Trendline' and a.get('tl_type')==scr.get('tl_type')]
                for m in matches: (acts if m['status']=='ACTIVE' else trigs).append(m)
            r = tk.Toplevel(self); r.geometry("400x500"); nb = ttk.Notebook(r); nb.pack(fill='both', expand=True)
            for name, lst in [("Active", acts), ("Broken", trigs)]:
                f = tk.Frame(nb); nb.add(f, text=f"{name} ({len(lst)})")
                lb = tk.Listbox(f, font=("Consolas",10)); lb.pack(fill='both', expand=True)
                for x in lst: lb.insert('end', f"{x['symbol']} - {x['name']}")
                lb.bind('<Double-1>', lambda e, l=lb: update_chart(l.get(l.curselection()[0]).split(' - ')[0], '1D'))
        else: self.run_analysis(scr, True)

    # --- DASHBOARD TAB ---
    def build_dash(self):
        p = self.tabs['Dash']
        f_top = tk.Frame(p, pady=5); f_top.pack(fill='x', padx=5)
        tk.Button(f_top, text="➕ New Dashboard", command=lambda: self.cfg_dash(), bg='#009688', fg='white').pack(fill='x')
        cols = ('Name', 'Watchlist', 'Metric')
        self.tr_dash = ttk.Treeview(p, columns=cols, show='headings'); self.tr_dash.pack(fill='both', expand=True, padx=5)
        for c,w in zip(cols, [80, 80, 120]): self.tr_dash.heading(c, text=c, command=lambda _c=c: self.sort_tree(self.tr_dash, _c, DASHBOARDS)); self.tr_dash.column(c, width=w)
        self.tr_dash.bind("<Double-1>", lambda e: self.cfg_dash(int(self.tr_dash.selection()[0])) if self.tr_dash.selection() else None)
        f_bot = tk.Frame(p, pady=5); f_bot.pack(fill='x', padx=5)
        tk.Button(f_bot, text="ANALYZE", command=self.run_dash, bg='#4CAF50').pack(side='left', fill='x', expand=True)
        tk.Button(f_bot, text="Delete", command=self.del_dash).pack(side='right', fill='x', expand=True)
        self.ref_dash()

    def ref_dash(self):
        self.tr_dash.delete(*self.tr_dash.get_children())
        for d in DASHBOARDS: self.tr_dash.insert('','end',values=(d['name'], d['watchlist'], f"{d['dir']} {d['type']} {d['value']}"), iid=str(d['id']))

    def cfg_dash(self, did=None):
        w = tk.Toplevel(self); w.geometry("300x400")
        ex = next((x for x in DASHBOARDS if x['id']==did), None)
        vn, vw = tk.StringVar(value=ex['name'] if ex else f"Dash {cnt['dash']}"), tk.StringVar(value=ex['watchlist'] if ex else list(self.wl_data.keys())[0])
        vt, vd, vv = tk.StringVar(value=ex.get('type','EMA') if ex else "EMA"), tk.StringVar(value=ex.get('dir','Above') if ex else "Above"), tk.StringVar(value=str(ex.get('value',200)) if ex else "200")
        tk.Label(w, text="Name").pack(); tk.Entry(w, textvariable=vn).pack()
        tk.Label(w, text="Watchlist").pack(); ttk.Combobox(w, textvariable=vw, values=list(self.wl_data.keys())).pack()
        tk.Label(w, text="Metric").pack(); ttk.Combobox(w, textvariable=vt, values=["Price", "EMA"]).pack()
        tk.Label(w, text="Condition").pack(); ttk.Combobox(w, textvariable=vd, values=["Above", "Below"]).pack()
        tk.Label(w, text="Value").pack(); tk.Entry(w, textvariable=vv).pack()
        def save():
            global cnt
            try: val = float(vv.get())
            except: return
            d = {'id': did if did else cnt['dash'], 'name': vn.get(), 'watchlist': vw.get(), 'type': vt.get(), 'dir': vd.get(), 'value': float(vv.get() or 0)}
            if ex: ex.update(d)
            else: DASHBOARDS.append(d); cnt['dash'] += 1
            self.save(FILES['dashboards'], DASHBOARDS); self.ref_dash(); w.destroy()
        tk.Button(w, text="SAVE", command=save).pack(pady=10)

    def del_dash(self):
        if self.tr_dash.selection():
            global DASHBOARDS; DASHBOARDS = [x for x in DASHBOARDS if str(x['id']) != self.tr_dash.selection()[0]]
            self.save(FILES['dashboards'], DASHBOARDS); self.ref_dash()
    def run_dash(self):
        if self.tr_dash.selection(): self.run_analysis(next((x for x in DASHBOARDS if str(x['id']) == self.tr_dash.selection()[0]), None), False)

    def run_analysis(self, item, is_scan):
        syms = self.wl_data.get(item['watchlist'], [])
        w = tk.Toplevel(self); w.geometry("300x120"); l = tk.Label(w, text="Init..."); l.pack(pady=20)
        p = ttk.Progressbar(w, length=250); p.pack()
        def _proc():
            pas, grn, red = [], [], []
            for i, s in enumerate(syms):
                try:
                    w.after(0, lambda v=i, t=s: [l.config(text=f"{v+1}/{len(syms)}: {t}"), p.configure(value=(v/len(syms))*100)])
                    df = fetch_data(s, '1D')
                    if df is not None and len(df) >= 2:
                        def chk(r):
                            v = r['close']
                            t = r[f"EMA_{int(item['value'])}"] if item['type']=='EMA' and f"EMA_{int(item['value'])}" in df.columns else item['value']
                            return v > t if item['dir'] == "Above" else v < t
                        cur, prv = chk(df.iloc[-1]), chk(df.iloc[-2])
                        if cur: pas.append(s)
                        if not is_scan:
                            if cur and not prv: grn.append(s)
                            if not cur and prv: red.append(s)
                except: pass
            w.after(0, w.destroy)
            w.after(0, lambda: self.show_res(item, len(syms), pas, grn, red, is_scan))
        threading.Thread(target=_proc, daemon=True).start()

    def show_res(self, item, tot, pas, grn, red, is_scan):
        r = tk.Toplevel(self); r.geometry("550x600"); r.title(f"Result: {item['name']}")
        if is_scan:
            tk.Label(r, text=f"Matches Found: {len(pas)}", font=("Bold", 12)).pack(pady=10)
            lb = tk.Listbox(r, font=('Consolas', 10)); lb.pack(fill='both', expand=True)
            for x in pas: lb.insert('end', x)
            lb.bind('<Double-1>', lambda e: update_chart(lb.get(lb.curselection()[0]), '1D') if lb.curselection() else None)
        else:
            f_sum = tk.Frame(r, bg='#f0f0f0', pady=10); f_sum.pack(fill='x')
            tk.Label(f_sum, text=f"Analyzed: {tot}", bg='#f0f0f0').pack()
            tk.Label(f_sum, text=f"Passing: {len(pas)} ({int(len(pas)/tot*100) if tot>0 else 0}%)", font=("Bold", 11), fg='#2962FF', bg='#f0f0f0').pack()
            tk.Label(f_sum, text=f"Changed: {len(grn)+len(red)}", font=("Bold", 10), bg='#f0f0f0').pack()
            nb = ttk.Notebook(r); nb.pack(fill='both', expand=True)
            f1, f2, f3 = tk.Frame(nb), tk.Frame(nb), tk.Frame(nb)
            nb.add(f1, text=f"Bullish ({len(grn)})"); nb.add(f2, text=f"Bearish ({len(red)})"); nb.add(f3, text=f"Passing ({len(pas)})")
            for f, l, c in [(f1, grn, 'green'), (f2, red, 'red'), (f3, pas, 'black')]:
                lb = tk.Listbox(f, font=('Consolas', 10), fg=c); lb.pack(fill='both', expand=True)
                for x in l: lb.insert('end', x)
                lb.bind('<Double-1>', lambda e, bx=lb: update_chart(bx.get(bx.curselection()[0]), '1D') if bx.curselection() else None)

# ================= MONITOR & MAIN =================
def check_alerts():
    for a in [x for x in ALERTS if x['status']=='ACTIVE']:
        try:
            df = fetch_data(a['symbol'], '1m')
            if df is not None:
                curr = df.iloc[-1]['close']
                tgt, trig = 0.0, False
                if a['type'] == 'Price': tgt = a['value']; trig = curr > tgt if a['dir']=='Above' else curr < tgt
                elif a['type'] == 'EMA': tgt = df.iloc[-1].get(f"EMA_{int(a['value'])}", 0); trig = curr > tgt if a['dir']=='Above' else curr < tgt
                elif a['type'] == 'Trendline' and 'tl_p1_ts' in a:
                    tgt = project(a['tl_p1_ts'], a['tl_p1_val'], a['tl_p2_ts'], a['tl_p2_val'], df.iloc[-1]['ts'])
                    trig = curr < tgt if a.get('tl_type')=='Up' else curr > tgt
                if trig:
                    a['status'] = '🔥 FIRED'; send_telegram(f"ALERT: {a['name']} | {a['symbol']} | {curr:.2f}")
                    with open(FILES['alerts'], 'w') as f: json.dump(ALERTS, f, indent=4)
                    if SIDEBAR: SIDEBAR.after(0, SIDEBAR.ref_al)
        except: pass

def monitor():
    while IS_MONITORING:
        if AUTO_MONITOR: check_alerts(); time.sleep(5)
        else: time.sleep(2)

def chart_thread():
    global CHART_REF
    chart = Chart(toolbox=True, width=1000, height=800); CHART_REF = chart
    chart.active_symbol = "RELIANCE.NS"
    chart.ema_lines = {p: chart.create_line(name=f'EMA {p}', color=c, width=1) for p,c in EMA_SETTINGS.items()}
    chart.legend(visible=True)
    def on_chg(c): update_chart(chart.active_symbol, c.topbar['interval'].value)
    chart.topbar.switcher('interval', ('1m','5m','1H','1D','1W','1M'), default='1D', func=on_chg)
    for p in EMA_SETTINGS: chart.topbar.switcher(f'ema_{p}', (f'EMA {p} Off', f'EMA {p} On'), default=f'EMA {p} Off', func=lambda c: update_chart(chart.active_symbol, c.topbar['interval'].value))
    chart.topbar.textbox('status', 'Idle')
    update_chart("RELIANCE.NS", "1D")
    chart.show(block=True); os._exit(0)

if __name__ == '__main__':
    for k, f in FILES.items():
        if os.path.exists(f):
            try:
                d = json.load(open(f))
                if k=='alerts': ALERTS.extend(d)
                elif k=='screeners': SCREENERS.extend(d)
                elif k=='dashboards': DASHBOARDS.extend(d)
            except: pass
    if ALERTS: cnt['alert'] = max(x['id'] for x in ALERTS) + 1
    if SCREENERS: cnt['scr'] = max(x['id'] for x in SCREENERS) + 1
    if DASHBOARDS: cnt['dash'] = max(x['id'] for x in DASHBOARDS) + 1
    
    threading.Thread(target=chart_thread, daemon=True).start()
    threading.Thread(target=monitor, daemon=True).start()
    SIDEBAR = Sidebar(); SIDEBAR.mainloop()
