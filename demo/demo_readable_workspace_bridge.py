"""Run with Python, optionally --keep. Never launches an Agent or changes the clipboard."""

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from zipfile import ZIP_DEFLATED, ZipFile


def sample_files(root):
    from PIL import Image, ImageDraw, ImageFont

    template = root / "实验报告模板.docx"
    with ZipFile(template, "w", ZIP_DEFLATED) as doc:
        doc.writestr("[Content_Types].xml", """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
            <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
            <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
            </Types>""")
        doc.writestr("_rels/.rels", """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
            <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
            </Relationships>""")
        paragraphs = "".join(f"<w:p><w:r><w:t>{line}</w:t></w:r></w:p>"
                             for line in ("实验三 · 单摆测量", "姓名与学号", "实验数据", "误差分析", "结论"))
        doc.writestr("word/document.xml", f"""<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
            <w:body>{paragraphs}</w:body></w:document>""")
    screenshot = root / "通知截图.png"
    image = Image.new("RGB", (820, 200), "#eaf3fb")
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype(str(Path(os.environ.get("WINDIR", "")) / "Fonts/msyh.ttc"), 28)
        notice = "大学物理实验 · 课程通知\n12 月 18 日前提交单摆测量实验报告，请附误差分析。"
    except OSError:
        font = ImageFont.load_default()
        notice = "Physics lab notice\nSubmit the pendulum report with error analysis by Dec 18."
    draw.multiline_text((35, 45), notice, font=font, fill="#134b75", spacing=20)
    image.save(screenshot)
    return template, screenshot


def tree(folder, indent=""):
    print(indent + folder.name + "/")
    for item in sorted(folder.iterdir(), key=lambda p: (p.is_file(), p.name)):
        if item.is_dir():
            tree(item, indent + "  ")
        else:
            print(indent + "  " + item.name)


def run(root):
    # Configuration constants are initialized on the first bridge import.
    os.environ.update(HOME=str(root), USERPROFILE=str(root), WECHAT_BRIDGE_DATA_DIR=str(root),
                      QQ_TODO_HOME=str(root / "qq"), WECOM_TODO_HOME=str(root / "wecom"))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from bridge import agent_bridge, course, handoffs, personal
    from bridge.storage import InboxStore
    from bridge.task_api import TaskAPI
    from bridge.task_service import uid

    store = InboxStore(root / "inbox.db")
    api = TaskAPI(store, local=True)
    service, builder = store.service, api.actions.builder
    course.sync_export(dict(version=1, tasks=[dict(
        title="实验三报告", courseName="大学物理实验", due="2026-12-18 18:00",
        requirements="按模板整理单摆测量数据，列出误差来源。",
        sourceRef=dict(provider="campus", accountKey="demo", courseId="physics", homeworkId="3"),
    )]), service)
    lab = store.list_tasks(source_platform="course")[0]
    mentor = service.create(title="活动总结", scheduled_date="2026-12-12", source_platform="manual",
                            detail="整理学友答疑活动的出席情况和后续安排。")[0]
    with service.transaction() as db:
        personal.assign(db, "task", mentor.task_uuid, ["mentor"])
    builder.export(mentor.id, mentor.revision)
    for file in sample_files(root):
        lab = builder.attach(lab.id, file, lab.revision)
    base, _ = builder.export(lab.id, lab.revision)
    notes = base / "requirements.md"
    original = notes.read_bytes() + "\n我已手改：保留测量原始记录。\n".encode()
    notes.write_bytes(original)
    lab = service.change(lab.id, "edit", {"notes": "附周期计算和误差分析。"})
    builder.export(lab.id, lab.revision)
    conflicts = json.loads((base / "manifest.json").read_bytes())["conflicts"]
    assert notes.read_bytes() == original and len(conflicts) == 1
    assert "误差分析" in (base / conflicts[0]).read_text(encoding="utf-8")
    print("防覆写通过 · 手改 requirements.md 原样保留，新版另存为", conflicts[0])

    print("\n本机接口探测（不启动外部程序，不写剪贴板）")
    for item in api.request("GET", "/api/v1/handoff-targets")["targets"]:
        state = "可用" if item["available"] else "未检测到"
        print(f"  {item['id']:15} {item['kind']:10} {item['trust']:9} {state}")

    print("\n准备真实交接快照，仅模拟 Agent 输出")
    for task, key in ((lab, "codex_desktop"), (mentor, "claude_code"), (lab, "codex_cli")):
        h = api.request("POST", f"/api/v1/tasks/{task.id}/handoffs",
                        dict(expected_revision=task.revision, target=key), uid())
        path = Path(h["path"])
        print(" ", key, "→", path.relative_to(root).as_posix())
        row = api.actions.get(h["run_id"])
        manifest = handoffs.verify_inputs(builder, row)
        if key == "codex_desktop":
            print("   深链", h["url"].split("?")[0], "· 参数 path、prompt")
        if key == "claude_code":
            print("   指令", h["prompt"])
        if key == "codex_cli":
            bundle = builder.bundle(task, h["run_id"], path, row["manifest_hash"])
            print("   图片参数", *["-i " + a.name for a in bundle.attachments if a.kind == "image"])
            print(agent_bridge.clipboard_text(path.relative_to(root), h["prompt"], manifest["files"]))

    (path / "outputs/实验三初稿.md").write_text("# 单摆测量\n请核对实验数据与计时误差。", encoding="utf-8")
    monitor = handoffs.Monitor(api.actions)
    monitor.scan()
    time.sleep(2.1)
    monitor.scan()
    artifact, = service.related(lab.id, "artifacts")
    assert artifact["verification"] == "verified" and service.get(lab.id).status == "review"
    print("\nMonitor ·", artifact["path"], "→ verified / review（等待人工验收）\n")
    tree(root / "workspaces")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="在临时目录中实测可读工作区和多 Agent 交接。")
    parser.add_argument("--keep", action="store_true", help="保留演示目录并打印绝对路径")
    if parser.parse_args().keep:
        directory = Path(tempfile.mkdtemp(prefix="workspace-demo-"))
        print("演示目录", directory)
        run(directory)
    else:
        with tempfile.TemporaryDirectory(prefix="workspace-demo-") as directory:
            run(Path(directory))
        print("\n临时演示目录已清理。使用 --keep 可保留目录。")
