"""Only build the collaboration UI delta. No app binaries or user directories are inputs."""

import base64
from difflib import SequenceMatcher
from hashlib import sha256
import os
from pathlib import Path
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BASES = {"4.0.5.1": "7c79148bbb7941986c5ad7bf0c0cf5eb0b97eb5c",
         "4.0.6": "1f35db7b3b5e4da441bafc182973f3986c5af350"}
EXE = "BeiyangWorkbench-Collaboration-4.1.0-win-x64-Update.exe"


def base(version, path="workbench.html"):
    return subprocess.check_output(
        ["git", "show", BASES[version] + ":bridge/" + path], cwd=ROOT
    ).decode().replace("\r\n", "\n")


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"Unexpected page structure near {old[:36]}")
    return text.replace(old, new, 1)


def upgrade(version):
    """Apply just the collaboration UI edits, retaining the specific host's other functions."""
    old = base(version)
    source = (ROOT / "bridge/workbench.html").read_text(encoding="utf-8")
    css = (ROOT / "bridge/tju/workbench.css").read_text(encoding="utf-8")
    addition = css[css.index("#feedbackLink:not([hidden])"):].strip()
    ui = source[source.index("    let lastFeedRead"):source.index("    function reminderCenter")]
    ui = (ui[:ui.index("      const t3 =")] + "      const summary = installedSummary(info);\n"
          + ui[ui.index("      const rows = page.rows.map(e=>"):])
    ui = replace_once(ui, "summary+health+", "summary+")
    ui = replace_once(ui, 'api("collaboration")', "installedCollaboration()")
    ui = replace_once(ui, "lastFeedRead=0;", "lastFeedRead=Date.now()-30000;")
    ui = (HERE / "compat.js").read_text(encoding="utf-8") + "\n" + ui
    link = source[source.index('          <button id="feedbackLink"'):source.index('          <div id="list">')]
    additions = [
        ('  <header class="campus-head">', f'  <style>\n{addition}\n  </style>\n', ""),
        ('          <div id="list">', link, ""),
        ('      results: "成果验收",', "", '\n      collaboration: "协作动态",'),
        ('      $("messageActions").hidden = view!=="today";', "", '\n      $("feedbackLink").hidden = true;'),
        ('    function reminderCenter(info)', ui, ""),
        ('      versionSeq = stamp.seq;\n      connectionRestored();', "",
         '\n      if(view==="collaboration")return refreshFeed(id);\n      if(view==="today")void refreshFeed(id);'),
        ('          else if(d.turn==="reminders")reminderCenter(JSON.parse(manageSnapshot));', "",
         '\n          else if(d.turn==="collaboration")collaborationCenter(JSON.parse(manageSnapshot));'),
        ('        focusUI.calibrate(version.server_time);\n        focusUI.tick();', "",
         '\n        if(id===loadId && version.seq===versionSeq && Date.now()-lastFeedRead>45000)void refreshFeed(id);'),
    ]
    for needle, before, after in additions:
        old = replace_once(old, needle, before + needle + after)
    old = replace_once(old, '"results", "patrols", "reminders"', '"results", "collaboration", "patrols", "reminders"')
    return replace_once(old, '["AI 助手", ["results","runs"]]', '["AI 助手", ["results","collaboration","runs"]]')


def edits(old, new):
    original, result = old.split("\n"), new.split("\n")
    operations = SequenceMatcher(None, original, result, autojunk=False).get_opcodes()
    for op, first, end, start, last in reversed(operations):
        if op == "equal":
            continue
        assert op in ("insert", "replace") and last > start
        inserted = "\n".join(result[start:last])
        assert inserted and not any(word in inserted for word in ("Weixin.exe", "readerMode", "wechat-cli", "api_key"))
        yield f"{first} {end-first} " + base64.b64encode(inserted.encode()).decode()


def build():
    compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    dest = ROOT / "dist" / EXE
    dest.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="beiyang-ui-") as directory:
        temp = Path(directory)
        cmd = [str(compiler), "/nologo", "/target:winexe", "/optimize+", "/platform:x64",
               "/codepage:65001", "/reference:System.Windows.Forms.dll", "/out:" + str(temp / EXE)]
        manifest = []
        for version in BASES:
            old, new = base(version), upgrade(version)
            manifest.append(f"{version} {sha256(old.encode()).hexdigest()} {sha256(new.encode()).hexdigest()}")
            resource = temp / version
            resource.write_bytes("\n".join(edits(old, new)).encode())
            cmd.append(f"/resource:{resource},{version}")
        (temp / "versions").write_bytes("\n".join(manifest).encode())
        cmd.extend([f"/resource:{temp / 'versions'},versions", str(HERE / "Update.cs")])
        subprocess.run(cmd, cwd=temp, check=True)
        dest.write_bytes((temp / EXE).read_bytes())
        print(*manifest, sep="\n")
        print(dest.name, sha256(dest.read_bytes()).hexdigest())


if __name__ == "__main__":
    build()
