"""Synthetic, offline task fixtures for browser and Qt boundary tests."""

from datetime import date


def seed(store, count=1201):
    day = date.today().isoformat()
    with store.service.transaction() as db:
        for i in range(count):
            store.service.create(db=db, title=f"测试任务 {i:05d}", scheduled_date=day)
        store.service.create(db=db, title="超长标题 " + "边界" * 235, scheduled_date=day,
                             source_title="长来源" * 45, priority="high", decision="candidate")
        store.service.create(db=db, title="特殊字符 <b>示例</b> & '引号'", scheduled_date=day,
                             notes="第一行\n第二行")
        store.service.create(db=db, title="固定任务", pinned=True)
