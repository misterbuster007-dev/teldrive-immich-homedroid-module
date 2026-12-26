import os, zipfile, stat
SRC = "/mnt/c/Users/Richard/Downloads/Telegram_cloud_Project/teldrive-module-zip"
OUT = "/mnt/c/Users/Richard/Downloads/Telegram_cloud_Project/teldrive-immich-homedroid-module.zip"
try: os.remove(OUT)
except FileNotFoundError: pass
with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as z:
    for root, dirs, files in os.walk(SRC):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        rel_root = os.path.relpath(root, SRC)
        if rel_root != ".":
            arc = rel_root.replace(os.sep, "/") + "/"
            zi = zipfile.ZipInfo(arc); zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = (stat.S_IMODE(os.stat(root).st_mode) | 0o040000) << 16
            z.writestr(zi, "")
        for fn in files:
            if fn.endswith(".pyc"): continue
            full = os.path.join(root, fn)
            arc = os.path.relpath(full, SRC).replace(os.sep, "/")
            zi = zipfile.ZipInfo(arc); zi.compress_type = zipfile.ZIP_DEFLATED
            st = os.stat(full)
            zi.external_attr = (stat.S_IMODE(st.st_mode) | 0o100000) << 16
            zi.date_time = (2026, 12, 25, 0, 0, 0)
            with open(full, "rb") as f: data = f.read()
            z.writestr(zi, data)
print("done")