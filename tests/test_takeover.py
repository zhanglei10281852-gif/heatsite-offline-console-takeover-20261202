import io
import json
import contextlib
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from heatsite.cli import main, exercise, read_json
from heatsite.model import DomainError
from support import CONFIGURATION, StationTests

OFFLINE_SCENARIO = CONFIGURATION.parents[0] / "offline-shift.json"
OFFLINE_SITE = CONFIGURATION.parents[0] / "offline-site.json"


class TakeoverContractTests(StationTests):
    """委托条款与配置能力。"""

    def delegate(self, key="del-east", operator="chen", districts=("east",),
                 actions=("close", "open"), power=(2, 5), expires=24, now=2):
        return self.receive("delegate", now, {
            "delegation": key, "operator": operator, "districts": list(districts),
            "actions": list(actions), "power": list(power), "expires": expires})

    def test_delegate_records_all_four_agreed_terms(self):
        row = self.delegate()
        self.assertEqual(row["id"], "del-east")
        self.assertEqual(row["operator"], "chen")
        self.assertEqual(row["districts"], ["east"])
        self.assertEqual(row["actions"], ["close", "open"])
        self.assertEqual([row["power_low"], row["power_high"]], [2, 5])
        self.assertEqual(row["expires"], 24)
        self.assertEqual(row["state"], "active")
        self.assertFalse(row["expired"])
        self.assertEqual(self.station.query("delegation", {"delegation": "del-east"})["id"],
                         "del-east")
        self.assertEqual([d["id"] for d in self.station.query("delegations", {})], ["del-east"])
        self.assertEqual(
            [d["id"] for d in self.station.query("delegations", {"state": "claimed"})], [])

    def test_delegate_rejects_bad_terms(self):
        self.delegate()
        duplicate = {"delegation": "del-east", "operator": "chen", "districts": ["east"],
                     "actions": ["open"], "power": [2, 5], "expires": 24}
        self.failure("delegation-exists", "delegate", 2, duplicate)
        self.failure("format", "delegate", 2, {
            "delegation": "bad-power", "operator": "chen", "districts": ["east"],
            "actions": ["open"], "power": [9, 2], "expires": 24})
        self.failure("unknown-district", "delegate", 2, {
            "delegation": "bad-zone", "operator": "chen", "districts": ["mars"],
            "actions": ["open"], "power": [2, 5], "expires": 24})
        self.failure("format", "delegate", 2, {
            "delegation": "bad-action", "operator": "chen", "districts": ["east"],
            "actions": ["purge"], "power": [2, 5], "expires": 24})
        self.failure("window", "delegate", 10, {
            "delegation": "past-expiry", "operator": "chen", "districts": ["east"],
            "actions": ["open"], "power": [2, 5], "expires": 5})

    def test_capability_flag_is_exposed_on_device_view(self):
        east = self.station.query("device", {"device": "sel-east"})
        west = self.station.query("device", {"device": "sel-west"})
        north = self.station.query("device", {"device": "sel-north"})
        self.assertTrue(east["local_takeover"])
        self.assertFalse(west["local_takeover"])
        self.assertTrue(north["local_takeover"])


class TakeoverContrastTests(StationTests):
    """同一站点对照：支持离线 / 不支持离线 / 越过约定范围。"""

    def delegate(self, key="del-east", operator="chen", districts=("east",),
                 actions=("close", "open"), power=(2, 5), expires=24, now=2):
        return self.receive("delegate", now, {
            "delegation": key, "operator": operator, "districts": list(districts),
            "actions": list(actions), "power": list(power), "expires": expires})

    def local(self, district, seq, captured, delegation, *, action="open", result="executed",
              local_action="la-1", target="buffer", amount=4, now=None, position=None,
              authority=None, ref=None):
        if position is None:
            position = target if action == "open" and result == "executed" else None
        values = {"position": position, "settled": True, "delegation": delegation,
                  "local_action": local_action, "action": action, "result": result,
                  "amount": amount}
        if target is not None:
            values["target"] = target
        if authority is not None:
            values["authority"] = authority
        return self.packet(f"sel-{district}", seq, captured, values, now=now, ref=ref)

    def test_capable_in_scope_device_accepts_offline_action(self):
        self.delegate()
        response = self.local("east", 2, 5, "del-east", ref="east-local-ok")
        action = response["takeover"]["action"]
        self.assertEqual(action["status"], "proved")
        self.assertTrue(action["executed"])
        self.assertFalse(action["result_unknown"])
        self.assertEqual(action["proof"], "east-local-ok")
        summary = self.station.query("district", {"district": "east"})["takeover"]
        self.assertEqual(summary["status"], "active")

    def test_incapable_device_cannot_act_offline_even_with_delegation(self):
        self.delegate(key="del-west", operator="chen-w", districts=["west"],
                      actions=["open"], power=[2, 5], expires=24)
        with self.assertRaises(DomainError) as problem:
            self.local("west", 2, 5, "del-west", target="geo", position="geo",
                       ref="west-local-denied")
        self.assertEqual(problem.exception.code, "takeover-unsupported")
        # 被拒绝的反馈未落库，当前阀位仍是启动基线
        device = self.station.query("device", {"device": "sel-west"})
        self.assertEqual(device["observation"]["seq"], 1)
        delegation = self.station.query("delegation", {"delegation": "del-west"})
        self.assertEqual(delegation["local_actions"], [])
        self.assertEqual(delegation["actions"], ["open"])

    def test_out_of_scope_district_power_action_and_expiry_are_rejected(self):
        self.delegate()
        # north 装置本身支持离线，但委托只覆盖 east
        with self.assertRaises(DomainError) as problem:
            self.local("north", 2, 5, "del-east", ref="north-scope-denied")
        self.assertEqual(problem.exception.code, "delegation-scope")
        # 功率超出约定范围
        with self.assertRaises(DomainError) as problem:
            self.local("east", 3, 6, "del-east", local_action="la-power", amount=9,
                       ref="power-denied")
        self.assertEqual(problem.exception.code, "delegation-power")
        # 动作不在允许列表
        self.delegate(key="del-close", actions=["close"], power=[2, 4], expires=30)
        with self.assertRaises(DomainError) as problem:
            self.local("east", 3, 6, "del-close", local_action="la-action", amount=4,
                       ref="action-denied")
        self.assertEqual(problem.exception.code, "delegation-action")
        # 采集时刻晚于设备本地到期
        self.delegate(key="del-exp", power=[2, 4], expires=8)
        with self.assertRaises(DomainError) as problem:
            self.local("east", 4, 9, "del-exp", local_action="la-expired", amount=4,
                       ref="expired-denied")
        self.assertEqual(problem.exception.code, "delegation-expired")


class TakeoverWorkflowTests(StationTests):
    def delegate_east(self, now=4, power=(2, 5), expires=24):
        return self.receive("delegate", now, {
            "delegation": "del-east", "operator": "chen", "districts": ["east"],
            "actions": ["close", "open"], "power": list(power), "expires": expires})

    def local(self, district, seq, captured, delegation, *, local_action, result="executed",
              action="open", target="buffer", amount=4, now=None, position=None,
              authority=None, ref=None):
        if position is None:
            position = target if action == "open" and result == "executed" else None
        values = {"position": position, "settled": True, "delegation": delegation,
                  "local_action": local_action, "action": action, "result": result,
                  "amount": amount}
        if target is not None:
            values["target"] = target
        if authority is not None:
            values["authority"] = authority
        return self.packet(f"sel-{district}", seq, captured, values, now=now, ref=ref)

    def adoption(self, key="east-back", start=14, end=40, requested=4, minimum=2):
        return {"id": key, "start": start, "end": end, "requested": requested,
                "minimum": minimum, "temperature": 680}

    def test_unknown_result_keeps_worst_case_hold_after_reconnect_and_expiry(self):
        self.delegate_east(now=2, power=(2, 4), expires=18)
        self.packet("sel-east", 2, 3, {"state": "down"}, now=3, kind="link", ref="e-down")
        response = self.local("east", 3, 5, "del-east", local_action="la-backup",
                              result="accepted", amount=4, position=None, now=5, ref="e-acc")
        action = response["takeover"]["action"]
        self.assertEqual(action["status"], "unknown")
        self.assertTrue(action["result_unknown"])
        self.assertFalse(action["executed"])
        self.assertTrue(action["authority_at_capture"]["locally_valid"])
        # 结果未知按委托功率上界做最坏占用
        items = self.station.takeover.capacity_items()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["amount"], 4)
        self.assertEqual(items[0]["kind"], "offline-unknown")
        # 重连且委托已到本地到期时刻，占用仍不消失
        self.packet("sel-east", 4, 12, {"state": "up"}, now=20, kind="link", ref="e-up")
        view = self.station.query("delegation", {"delegation": "del-east"})
        self.assertTrue(view["expired"])
        self.assertEqual(len(self.station.takeover.capacity_items()), 1)
        action_view = view["local_actions"][0]
        self.assertEqual(action_view["status"], "unknown")
        self.assertTrue(action_view["result_unknown"])
        # 接班人申领后仍不能回收：区域未按实物接回
        self.receive("claim-delegation", 20, {"delegation": "del-east", "operator": "li"})
        self.failure("takeover-not-returned", "reclaim-delegation", 20,
                     {"delegation": "del-east", "operator": "li"})
        desk = self.station.query("handoff", {"districts": ["east"]})
        self.assertIn("takeover-active", [a["kind"] for a in desk["districts"][0]["attention"]])
        self.receive("open-case", 20, {"case": "c-east", "district": "east",
                                        "category": "takeover", "related": "del-east"})
        self.receive("assign-case", 20, {"case": "c-east", "operator": "li"})
        self.failure("case-unresolved", "close-case", 20, {"case": "c-east", "operator": "li"})
        check = self.station.query("check", {})
        self.assertFalse(check["ok"])
        self.assertIn("takeover-result-unknown", [i["kind"] for i in check["issues"]])

    def test_full_claim_verify_restore_reclaim_and_case_close_loop(self):
        # 既有中心业务：east 经 geo 供热，预约在 12 结束；交班时中心发出关阀指令
        self.serve_east(end=12)
        self.delegate_east(now=4)
        self.selector("east", 3, 7, "geo", ref="east-stable")
        iso = self.receive("isolate", 8, {"transfer": "iso-handover", "district": "east"})
        self.assertEqual(iso["commands"][0]["id"], "cmd-2")
        self.packet("sel-east", 4, 9, {"state": "down"}, now=9, kind="link", ref="e-down")
        # 中心在看不到旁站时先为 north 在旁路余量内安排 5 单位
        north = self.reserve("north-side", zone="north", plant="buffer", start=10, end=30,
                             requested=5, minimum=2, now=10)
        self.assertEqual(north["amount"], 5)
        # 旁站离线打开备用路：先只有受理回证（结果未知，最坏按上界 5 计入）
        self.local("east", 5, 10, "del-east", local_action="la-backup", result="accepted",
                   amount=4, position=None, now=11, ref="e-acc")
        check = self.station.query("check", {})
        alt_over = next(i for i in check["issues"]
                        if i.get("resource") == "pipe/alt" and i["kind"] == "takeover-capacity-exceeded")
        self.assertEqual(alt_over["load"], 10)  # north 5 + 未决最坏 5 > alt 容量 9
        # 共管上限不足时，新的旁路分配被拒绝
        self.failure("cannot-reserve", "reserve", 11, {
            "booking": "east-try", "plant": "buffer",
            "demand": self.demand("east", 12, 30, requested=2, minimum=2)})
        # 最终实稳回证到达（迟报），实际 4 单位；旧关阀命令同时超时
        self.local("east", 6, 11, "del-east", local_action="la-backup", result="executed",
                   amount=4, now=12, ref="e-exe")
        iso_view = self.station.query("transfer", {"transfer": "iso-handover"})
        self.assertEqual(iso_view["state"], "blocked")
        self.assertEqual(iso_view["reason"], "command-timeout")
        check2 = self.station.query("check", {})
        self.assertFalse(any(i.get("resource") == "pipe/alt"
                             and i["kind"] == "takeover-capacity-exceeded" for i in check2["issues"]))
        # 重连、接班人申领、登记交班事项
        self.packet("sel-east", 7, 12, {"state": "up"}, now=13, kind="link", ref="e-up")
        self.receive("claim-delegation", 13, {"delegation": "del-east", "operator": "li"})
        self.receive("open-case", 13, {"case": "c-east", "district": "east",
                                       "category": "takeover", "related": "del-east"})
        self.receive("assign-case", 13, {"case": "c-east", "operator": "li"})
        # 最新实物回证：装置已停止接纳旧委托权限（authority=center）
        ret = self.packet("sel-east", 8, 14,
                          {"position": "buffer", "settled": True, "authority": "center"},
                          now=14, ref="e-ret")
        ret_id = ret["packet"]["id"]
        # 旧同代回证不能重新当作当前开关依据
        self.failure("reconciliation-proof", "restore", 14, {
            "delegation": "del-east", "district": "east", "operator": "li",
            "observation": "e-exe", "booking": self.adoption()})
        # 未申领的值班员不能办理接回（在另一个用例覆盖申领门），这里由 li 办理
        restored = self.receive("restore", 14, {
            "delegation": "del-east", "district": "east", "operator": "li",
            "observation": ret_id, "booking": self.adoption()})
        self.assertEqual(restored["state"], "confirmed")
        self.assertEqual(restored["order"]["state"], "isolated-clear")
        self.assertEqual(restored["booking"], "east-back")
        # 被离线接回取代的旧中心关阀任务办结
        self.assertEqual(self.station.query("transfer", {"transfer": "iso-handover"})["state"],
                         "abandoned")
        # 回收委托并结交班事项
        self.receive("reclaim-delegation", 15, {"delegation": "del-east", "operator": "li"})
        closed = self.receive("close-case", 15, {"case": "c-east", "operator": "li"})
        self.assertEqual(closed["state"], "closed")
        self.assertEqual(closed["closed_context"]["flag"], "takeover-returned")
        self.assertTrue(self.station.query("check", {})["ok"])
        handoff = self.station.query("handoff", {"districts": ["east"], "lookahead": 30})
        self.assertEqual(handoff["districts"][0]["takeover"]["status"], "returned")
        self.assertEqual(handoff["blockers"], 0)
        # 经确认独立的 west 工作继续由中心发新命令并完成
        self.packet("sel-west", 2, 15, {"position": None, "settled": True}, now=16, ref="w-fresh")
        self.reserve("west-new", zone="west", plant="geo", start=16, end=40,
                      requested=3, minimum=2, now=16)
        west = self.begin("west-new", "west-run", now=16)
        self.selector("west", 3, 17, "geo",
                      command=west["commands"][-1]["id"], result="executed", ref="w-open")
        self.assertEqual(self.station.query("transfer", {"transfer": "west-run"})["state"],
                         "complete")

    def test_restore_requires_claim_and_center_authority_proof(self):
        self.delegate_east(now=2)
        self.local("east", 2, 5, "del-east", local_action="la-1", amount=4, now=5, ref="e-local")
        # 未申领
        self.failure("delegation-claim", "restore", 6, {
            "delegation": "del-east", "district": "east", "operator": "li",
            "observation": "e-local"})
        self.receive("claim-delegation", 6, {"delegation": "del-east", "operator": "li"})
        # 已有最新阀位回证但缺少 center 权限标记 -> 设备尚未停止接纳旧权限
        self.failure("authority-not-released", "restore", 6, {
            "delegation": "del-east", "district": "east", "operator": "li",
            "observation": "e-local"})
        ret = self.packet("sel-east", 3, 7,
                          {"position": "buffer", "settled": True, "authority": "center"},
                          now=7, ref="e-ret")
        # 拿旧的本地回证充当当前依据被拒
        self.failure("reconciliation-proof", "restore", 7, {
            "delegation": "del-east", "district": "east", "operator": "li",
            "observation": "e-local", "booking": self.adoption(start=7)})
        out = self.receive("restore", 7, {
            "delegation": "del-east", "district": "east", "operator": "li",
            "observation": ret["packet"]["id"], "booking": self.adoption(start=7)})
        self.assertEqual(out["state"], "confirmed")
        interval = self.station.query("district", {"district": "east"})["intervals"][-1]
        self.assertEqual(interval["plant"], "buffer")
        self.assertEqual(interval["booking"], "east-back")

    def test_ordering_ambiguity_is_routed_to_review_then_adjudicated(self):
        self.serve_east(end=12)
        self.delegate_east(now=4, expires=30)
        iso = self.receive("isolate", 8, {"transfer": "iso-handover", "district": "east"})
        cmd2 = iso["commands"][0]["id"]
        # 离线开阀回证 c10
        self.local("east", 3, 10, "del-east", local_action="la-x", amount=4, now=10,
                   ref="e-local")
        # 中心关阀的执行回证 c11 晚于离线开阀，且在命令时限内被正常处理
        close = self.selector("east", 4, 11, None, command=cmd2, result="executed",
                              ref="e-close")
        self.assertEqual(close["transfer"]["state"], "complete")
        ret1 = self.packet("sel-east", 5, 13,
                           {"position": "buffer", "settled": True, "authority": "center"},
                           now=13, ref="e-ret1")
        self.receive("claim-delegation", 13, {"delegation": "del-east", "operator": "li"})
        self.receive("open-case", 13, {"case": "c-e", "district": "east",
                                      "category": "takeover", "related": "del-east"})
        self.receive("assign-case", 13, {"case": "c-e", "operator": "li"})
        # 先后冲突无法自动裁定 -> 转待核，事项不能结
        first = self.receive("restore", 13, {
            "delegation": "del-east", "district": "east", "operator": "li",
            "observation": ret1["packet"]["id"],
            "booking": self.adoption(key="east-back", start=13)})
        self.assertEqual(first["state"], "pending-review")
        self.assertEqual(first["order"]["state"], "ambiguous")
        self.failure("case-unresolved", "close-case", 13, {"case": "c-e", "operator": "li"})
        # 接班人取得更新的实物回证并裁定确认
        ret2 = self.packet("sel-east", 6, 15,
                           {"position": "buffer", "settled": True, "authority": "center"},
                           now=15, ref="e-ret2")
        second = self.receive("restore", 15, {
            "delegation": "del-east", "district": "east", "operator": "li",
            "observation": ret2["packet"]["id"],
            "booking": self.adoption(key="east-back", start=15),
            "adjudicate": "confirmed"})
        self.assertEqual(second["state"], "confirmed")
        self.assertEqual(second["order"]["state"], "ambiguous-adjudicated")
        self.receive("reclaim-delegation", 16, {"delegation": "del-east", "operator": "li"})
        closed = self.receive("close-case", 16, {"case": "c-e", "operator": "li"})
        self.assertEqual(closed["state"], "closed")
        trace = self.station.query("trace", {"kind": "delegation", "id": "del-east"})
        self.assertTrue(any(o["ref"] == "e-ret2" for o in trace["observations"]))

    def test_reclaim_waits_for_every_managed_district_and_scoped_check_sees_it(self):
        self.receive("delegate", 2, {
            "delegation": "del-multi", "operator": "chen",
            "districts": ["east", "west"], "actions": ["open"],
            "power": [2, 5], "expires": 30})
        self.receive("claim-delegation", 3, {"delegation": "del-multi", "operator": "li"})
        # east 有一个只有受理回证的未决动作；west 尚无动作
        self.local("east", 2, 5, "del-multi", local_action="la-e", result="accepted",
                   target="buffer", amount=4, position=None, now=5, ref="e-acc")
        scoped = self.station.query("check", {"district": "east"})
        self.assertIn("takeover-result-unknown", [i["kind"] for i in scoped["issues"]])
        self.failure("takeover-not-returned", "reclaim-delegation", 6,
                     {"delegation": "del-multi", "operator": "li"})
        # east 补齐实稳回证并接回（west 本就没有动作，无需接回）
        self.local("east", 3, 6, "del-multi", local_action="la-e", result="executed",
                   target="buffer", amount=4, now=7, ref="e-exe")
        ret = self.packet("sel-east", 4, 9,
                          {"position": "buffer", "settled": True, "authority": "center"},
                          now=9, ref="e-ret")
        self.receive("restore", 9, {
            "delegation": "del-multi", "district": "east", "operator": "li",
            "observation": ret["packet"]["id"],
            "booking": {"id": "east-back-m", "start": 9, "end": 40, "requested": 4,
                        "minimum": 2, "temperature": 680}})
        reclaimed = self.receive("reclaim-delegation", 10,
                                 {"delegation": "del-multi", "operator": "li"})
        self.assertEqual(reclaimed["state"], "reclaimed")
        board = self.station.query("takeover", {"district": "west"})
        self.assertEqual(board["status"], "none")


class OfflineScenarioFileTests(TestCase):
    def test_generated_offline_scenario_exercises_all_contrasts_and_completes(self):
        spec = read_json(str(OFFLINE_SCENARIO))
        checked = exercise(spec)
        records = checked["scenario"]
        self.assertEqual(len(records), 61)
        codes = {r.get("expected_error") for r in records if "expected_error" in r}
        self.assertEqual(codes, {"takeover-unsupported", "delegation-scope",
                                "delegation-power", "delegation-action",
                                "delegation-expired"})
        self.assertEqual(checked["station"]["now"], 21)
        self.assertEqual(checked["station"]["delegations_active"], 0)

    def test_cli_runs_offline_scenario_and_new_queries(self):
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = main(["--compact", "exercise", str(OFFLINE_SCENARIO)])
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["station"]["now"], 21)
        with TemporaryDirectory() as folder:
            db = str(Path(folder) / "offline.sqlite3")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--db", db, "--compact", "init", str(OFFLINE_SITE)]), 0)
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                code = main(["--db", db, "--compact", "query", "delegations"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(stdout.getvalue()), [])
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                code = main(["--db", db, "--compact", "query", "takeover"])
            self.assertEqual(code, 0)
            board = json.loads(stdout.getvalue())
            self.assertEqual({d["district"] for d in board["districts"]},
                             {"east", "west", "north"})
