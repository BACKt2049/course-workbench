"""Explicit platform submission evidence from Course Workbench."""


def submission(raw):
    """Only consume explicit, unambiguous evidence; numeric status is not guessed."""
    labels = {
        "已提交": "submitted",
        "已完成": "submitted",
        "已批改": "graded",
        "已评分": "graded",
        "未提交": "not_submitted",
        "未交": "not_submitted",
        "已退回": "returned",
        "已撤回": "withdrawn",
    }
    for field in ("statusName", "statusText", "submitStatusName"):
        if raw.get(field) in labels:
            return {"submissionStatus": labels[raw[field]], "submissionEvidence": field}
    if raw.get("submitDate") or raw.get("submitTime"):
        return {"submissionStatus": "submitted", "submissionEvidence": "submitDate/submitTime"}
    for field in ("isSubmitted", "submitted"):
        if isinstance(raw.get(field), bool):
            return {
                "submissionStatus": "submitted" if raw[field] else "not_submitted",
                "submissionEvidence": field,
            }
    return {"submissionStatus": "unknown"}
