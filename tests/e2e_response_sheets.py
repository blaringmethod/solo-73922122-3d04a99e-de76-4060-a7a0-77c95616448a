"""End-to-end scenarios for response sheets (run against a live instance).

Scenarios
---------
E. 发单/匿名视图/逐条答复/重复入账/空意见不能发单
F. 回避生效 -> 各单条目标撤回，原文与已收答复隐藏；撤回项答复拒收
G. 换审后发新单重新编号，已收答复随原意见带入；旧单条目号仍指原意见
H. 同一意见跨单只收一份；旧单迟交流程；reseed 后旧单失效

Usage:  python -I tests/e2e_response_sheets.py [base_url]
"""
import json
import sys
import time

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
PASS, FAILS = 0, []


def check(name, cond, detail=""):
    global PASS
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAILS.append((name, detail))
        print(f"  FAIL  {name}  {detail}")


def wait_job(client, job_id, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"{BASE}/api/reassignments/{job_id}").json()
        if job["status"] in ("done", "failed"):
            return job
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish")


def submit_with_text(client, order_no, text):
    return client.post(f"{BASE}/api/orders/submit",
                       json={"order_no": order_no, "review_text": text})


def main():
    c = httpx.Client(base_url=BASE, timeout=10)
    print("health:", c.get(f"{BASE}/health").json())

    # ------------------------------------------- E. issue / anonymity / reply
    print("\n=== E. 发单、匿名视图、逐条答复、重复入账 ===")
    c.post(f"{BASE}/api/admin/reseed")
    # seed: ORD-001 (R1->M1) submitted with text; ORD-002 (R2->M1) claimed
    issue = c.post(f"{BASE}/api/response-sheets",
                   json={"manuscript_id": "M1", "editor_note": "请逐条答复，月底前返回"})
    check("E0 仅有一条有文字的有效意见时即可发单", issue.status_code == 200, issue.text)
    sheet1 = issue.json()
    check("E1 首单编号 RS-001", sheet1["sheet_no"] == "RS-001", sheet1["sheet_no"])
    check("E2 条目从 1 起编号", [i["item_no"] for i in sheet1["items"]] == [1])
    check("E3 编辑侧发单返回含评阅人与派单号（内部视图）",
          sheet1["items"][0]["order_no"] == "ORD-001"
          and sheet1["items"][0]["reviewer_id"] == "R1")

    view = c.get(f"{BASE}/api/response-sheets/RS-001").json()
    dumped = json.dumps(view, ensure_ascii=False)
    check("E4 作者视图隐藏派单号", "ORD-" not in dumped, dumped)
    check("E5 作者视图隐藏评阅人信息", "R1" not in dumped and "reviewer" not in dumped, dumped)
    check("E6 作者可见意见正文与编辑附言",
          view["items"][0]["review_text"].startswith("选题切中")
          and view["editor_note"] == "请逐条答复，月底前返回")
    check("E7 作者视图条目为 active", view["items"][0]["status"] == "active")

    # unknown sheet
    check("E8 未知答复单返回 404",
          c.get(f"{BASE}/api/response-sheets/RS-999").status_code == 404)

    # manuscript without any textual submitted review (M3's orders are pending)
    no_text = c.post(f"{BASE}/api/response-sheets", json={"manuscript_id": "M3"})
    check("E9 无有效文字意见时发单返回 409", no_text.status_code == 409, no_text.text)
    check("E10 未知稿号发单返回 404",
          c.post(f"{BASE}/api/response-sheets", json={"manuscript_id": "MX"}).status_code == 404)

    # second submitted review with text on M1 -> new sheet gets two items
    submit_with_text(c, "ORD-002", "第二条意见：相关工作覆盖面不足，建议增补近三年顶会文献。")
    sheet2 = c.post(f"{BASE}/api/response-sheets",
                    json={"manuscript_id": "M1", "editor_note": "第二版意见"}).json()
    check("E11 换审前再发一单为 RS-002", sheet2["sheet_no"] == "RS-002")
    check("E12 RS-002 按当前有效意见编号 1..2",
          [i["item_no"] for i in sheet2["items"]] == [1, 2],
          json.dumps(sheet2["items"], ensure_ascii=False))
    order_nos = {i["item_no"]: i["order_no"] for i in sheet2["items"]}
    check("E13 条目按派单号定序（ORD-001 -> 1）",
          order_nos == {1: "ORD-001", 2: "ORD-002"}, str(order_nos))

    # batch reply on RS-002: item 1 ok, item 2 empty, item 9 missing
    r = c.post(f"{BASE}/api/response-sheets/RS-002/responses", json={"replies": [
        {"item_no": 1, "content": "已补充对比实验，见修订稿第 4 节。"},
        {"item_no": 2, "content": "   "},
        {"item_no": 9, "content": "不存在的条目"},
    ]}).json()
    by_no = {x["item_no"]: x["status"] for x in r["results"]}
    check("E14 批量答复逐条返回 accepted/empty/not_found",
          by_no == {1: "accepted", 2: "empty", 9: "not_found"}, json.dumps(r, ensure_ascii=False))
    check("E15 accepted 计数为 1", r["accepted"] == 1 and r["submitted"] == 3)

    # resubmit same opinion through the OTHER sheet (RS-001 item 1 == ORD-001)
    again = c.post(f"{BASE}/api/response-sheets/RS-001/responses", json={"replies": [
        {"item_no": 1, "content": "迟交的另一份答复，不应入账"},
    ]}).json()
    check("E16 同一意见跨单再交 -> already_received",
          again["results"][0]["status"] == "already_received", json.dumps(again, ensure_ascii=False))
    check("E17 返回先入账的内容与来源单",
          again["results"][0]["received"]["content"] == "已补充对比实验，见修订稿第 4 节。"
          and again["results"][0]["received"]["via_sheet_no"] == "RS-002")
    check("E18 再交不产生新入账（accepted=0）", again["accepted"] == 0)

    # reply visible on both sheets (same opinion), author view of RS-001
    v1 = c.get(f"{BASE}/api/response-sheets/RS-001").json()
    check("E19 原单视图也能看到随意见带入的答复",
          v1["items"][0].get("response", {}).get("content")
          == "已补充对比实验，见修订稿第 4 节。")

    # empty batch rejected by pydantic
    check("E20 空答复列表返回 422",
          c.post(f"{BASE}/api/response-sheets/RS-001/responses",
                 json={"replies": []}).status_code == 422)

    # ------------------------------------------- F. recusal -> withdrawn
    print("\n=== F. 回避生效：各单对应条目撤回，原文与答复隐藏 ===")
    rec = c.post(f"{BASE}/api/recusals",
                 json={"reviewer_id": "R1", "manuscript_id": "M1", "reason": "身份暴露"}).json()
    check("F0 回避作废 ORD-001", rec["voided_order_nos"] == ["ORD-001"])

    for sheet_no, item_index in (("RS-001", 0), ("RS-002", 0)):
        v = c.get(f"{BASE}/api/response-sheets/{sheet_no}").json()
        item = v["items"][item_index]
        check(f"F1 {sheet_no} 条目1 标为 withdrawn", item["status"] == "withdrawn",
              json.dumps(item, ensure_ascii=False))
        dumped = json.dumps(item, ensure_ascii=False)
        check(f"F2 {sheet_no} 撤回项隐藏原文", "选题切中" not in dumped, dumped)
        check(f"F3 {sheet_no} 撤回项隐藏已收答复", "已补充对比实验" not in dumped, dumped)

    # RS-002 item 2 (R2) stays active and keeps its anonymity
    v2 = c.get(f"{BASE}/api/response-sheets/RS-002").json()
    check("F4 未回避的条目仍 active 且文字可见",
          v2["items"][1]["status"] == "active"
          and v2["items"][1]["review_text"].startswith("第二条意见"))

    # reply to withdrawn item rejected
    wd = c.post(f"{BASE}/api/response-sheets/RS-002/responses", json={"replies": [
        {"item_no": 1, "content": "对撤回意见的答复"},
    ]}).json()
    check("F5 撤回项答复拒收（withdrawn）",
          wd["results"][0]["status"] == "withdrawn" and wd["accepted"] == 0)

    # editor view still carries provenance but hides text/reply for withdrawn
    ed = c.get(f"{BASE}/api/response-sheets", params={"manuscript_id": "M1"}).json()
    rs001 = next(s for s in ed["sheets"] if s["sheet_no"] == "RS-001")
    check("F6 编辑台账仍可见条目号/派单号/评阅人（内部）",
          rs001["items"][0]["order_no"] == "ORD-001"
          and rs001["items"][0]["reviewer_id"] == "R1")
    check("F7 编辑台账中撤回项同样隐藏原文与答复",
          rs001["items"][0]["review_text"] is None
          and "response" not in rs001["items"][0])

    # ------------------------------------------- G. re-assignment + new sheet
    print("\n=== G. 换审后发新单重新编号，答复随原意见带入 ===")
    done = wait_job(c, c.post(f"{BASE}/api/reassignments",
                              json={"delay_ms": 0}).json()["job_id"])["report"]
    check("G0 补派成功无缺评", done["shortages"] == {}, json.dumps(done, ensure_ascii=False))
    new_no = done["new_orders"][0]["order_no"]
    check("G1 补派单为新号", new_no == "ORD-011", new_no)
    # the replacement goes to R4, whose batch quota (3) is already full:
    # raise it so the replacement order can be claimed and handed back
    c.put(f"{BASE}/api/reviewers/quota", json={"reviewer_id": "R4", "quota": 4})

    # M1 currently: ORD-001 void (R1), ORD-002 submitted with text (R2),
    # ORD-011 pending (replacement). Only ORD-002 is an effective opinion.
    sheet3 = c.post(f"{BASE}/api/response-sheets",
                    json={"manuscript_id": "M1", "editor_note": "换审后新版"}).json()
    check("G2 新单编号 RS-003", sheet3["sheet_no"] == "RS-003")
    check("G3 新单只含当前有效意见，重新从 1 编号",
          [(i["item_no"], i["order_no"]) for i in sheet3["items"]] == [(1, "ORD-002")],
          json.dumps(sheet3["items"], ensure_ascii=False))

    v3 = c.get(f"{BASE}/api/response-sheets/RS-003").json()
    # ORD-002's reply was rejected as empty in E14, so no response carried over yet:
    check("G4 ORD-002 此前无有效答复，新单上暂无 response",
          "response" not in v3["items"][0], json.dumps(v3, ensure_ascii=False))

    # submit the ORD-002 reply through the new sheet
    rr = c.post(f"{BASE}/api/response-sheets/RS-003/responses", json={"replies": [
        {"item_no": 1, "content": "已增补 12 篇近三年文献，见参考文献 17-28。"},
    ]}).json()
    check("G6 新单上答复入账", rr["results"][0]["status"] == "accepted")

    # old sheet RS-002 item 2 points at the same opinion (ORD-002): reply travels back
    v2 = c.get(f"{BASE}/api/response-sheets/RS-002").json()
    check("G7 旧单 RS-002 的条目2 看到同一答复（随意见带入）",
          v2["items"][1].get("response", {}).get("content")
          == "已增补 12 篇近三年文献，见参考文献 17-28。")
    check("G8 旧单条目号始终指向发单时那份意见（RS-002 条目2 仍是 ORD-002 文字）",
          v2["items"][1]["review_text"].startswith("第二条意见"))

    # late submission through the OLD sheet for an opinion still effective
    late = c.post(f"{BASE}/api/response-sheets/RS-002/responses", json={"replies": [
        {"item_no": 2, "content": "旧单上的迟交答复"},
    ]}).json()
    check("G9 旧单迟交同一意见 -> already_received 并返回已收内容",
          late["results"][0]["status"] == "already_received"
          and late["results"][0]["received"]["content"]
          == "已增补 12 篇近三年文献，见参考文献 17-28。"
          and late["results"][0]["received"]["via_sheet_no"] == "RS-003")

    # replacement reviewer eventually submits text -> a further sheet picks it up
    c.post(f"{BASE}/api/orders/claim", json={"order_no": "ORD-011"})
    submit_with_text(c, "ORD-011", "补派评阅人意见：方法成立，但实验数据集偏小。")
    sheet4 = c.post(f"{BASE}/api/response-sheets", json={"manuscript_id": "M1"}).json()
    check("G10 补派意见交回后再发单含两条有效意见并重新编号 1..2",
          [(i["item_no"], i["order_no"]) for i in sheet4["items"]]
          == [(1, "ORD-002"), (2, "ORD-011")],
          json.dumps(sheet4["items"], ensure_ascii=False))
    v4 = c.get(f"{BASE}/api/response-sheets/RS-004").json()
    check("G11 新单条目1 自带此前已入账的答复",
          v4["items"][0]["response"]["content"]
          == "已增补 12 篇近三年文献，见参考文献 17-28。")
    check("G12 作者视图依旧匿名",
          "ORD-" not in json.dumps(v4, ensure_ascii=False))

    # ------------------------------------------- H. reseed invalidates
    print("\n=== H. 重置示例后旧答复单失效 ===")
    c.post(f"{BASE}/api/admin/reseed")
    check("H0 重置后旧单号查询 404",
          c.get(f"{BASE}/api/response-sheets/RS-001").status_code == 404)
    check("H1 重置后向旧单交答复 404",
          c.post(f"{BASE}/api/response-sheets/RS-001/responses",
                 json={"replies": [{"item_no": 1, "content": "x"}]}).status_code == 404)
    check("H2 重置后台账为空",
          c.get(f"{BASE}/api/response-sheets").json() == {"sheets": []})
    fresh = c.post(f"{BASE}/api/response-sheets", json={"manuscript_id": "M1"}).json()
    check("H3 重置后号段重新从 RS-001 起", fresh["sheet_no"] == "RS-001", fresh["sheet_no"])
    check("H4 重置后新单只含种子里有文字的 ORD-001 一条",
          [(i["item_no"], i["order_no"]) for i in fresh["items"]] == [(1, "ORD-001")])

    print(f"\n{'=' * 50}\n{PASS} checks passed, {len(FAILS)} failed")
    if FAILS:
        print(json.dumps(FAILS, ensure_ascii=False, indent=2))
        sys.exit(1)


if __name__ == "__main__":
    main()
