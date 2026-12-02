from __future__ import annotations

import json

from .model import Band, array, canonical, choice, identifier, integer, mapping, reject


LOCAL_ACTIONS = ("close", "open")
LOCAL_RESULTS = ("accepted", "executed", "rejected")


class TakeoverDesk:
    """离线委托、旁站本地动作与恢复中心办理。

    委托在中心联网时事先签发，约定可管区域、允许动作、功率范围和设备本地到期时刻。
    只有装位具备 ``local_takeover`` 能力（能隔离中心旧命令影响）的切换装置，
    其离线回报才会按委托权限采信。委托到期或链路重连都不会释放未获最终回证的占用。
    """

    def __init__(self, station):
        self.site = station.site
        self.store = station.store
        self.db = station.store.db
        self.telemetry = station.telemetry
        self.control = station.control
        self.commitments = station.commitments

    # ------------------------------------------------------------------ 委托生命周期

    def issue(self, raw, now):
        data = mapping(raw, "离线委托",
                       ("delegation", "operator", "districts", "actions", "power", "expires"))
        ref = identifier(data["delegation"], "委托号")
        if self.store.one("SELECT id FROM delegations WHERE id=?", (ref,)):
            reject("delegation-exists", f"委托号已存在 {ref}")
        operator = identifier(data["operator"], "旁站值守员")
        districts = []
        for value in array(data["districts"], "可管区域", 100):
            zone = identifier(value, "换热区")
            if zone in districts:
                reject("duplicate", "委托可管区域重复")
            self.site.district(zone)
            districts.append(zone)
        if not districts:
            reject("format", "委托至少约定一个可管区域")
        actions = []
        for value in array(data["actions"], "允许动作", 20):
            action = choice(value, "实际动作", LOCAL_ACTIONS)
            if action not in actions:
                actions.append(action)
        if not actions:
            reject("format", "委托至少约定一项允许的实际动作")
        power = Band.read(data["power"], "功率范围", 1, 1_000_000_000)
        expires = integer(data["expires"], "设备本地到期时刻", 0, 10**12)
        if expires < now:
            reject("window", "委托的设备本地到期时刻不能早于中心签发时刻")
        self.db.execute(
            """INSERT INTO delegations(id,operator,districts,actions,power_low,power_high,issued,expires,state)
               VALUES(?,?,?,?,?,?,?,?,'active')""",
            (ref, operator, canonical(districts), canonical(actions),
             power.low, power.high, now, expires),
        )
        self.store.log(now, "delegation-issued", ref,
                       {"operator": operator, "districts": districts, "actions": actions,
                        "power": power.pair(), "expires": expires})
        return self.get(ref, now)

    def claim(self, raw, now):
        data = mapping(raw, "接班人申领委托", ("delegation", "operator"))
        ref = identifier(data["delegation"], "委托号")
        operator = identifier(data["operator"], "接班人")
        delegation = self._require(ref)
        if delegation["state"] == "reclaimed":
            reject("delegation-reclaimed", "委托已回收，不能再申领")
        if delegation["claim_operator"] and delegation["claim_operator"] != operator:
            reject("delegation-claim", f"委托已由 {delegation['claim_operator']} 申领")
        if not delegation["claim_operator"]:
            self.db.execute(
                "UPDATE delegations SET state='claimed',claim_operator=?,claimed=? WHERE id=?",
                (operator, now, ref),
            )
            self.store.log(now, "delegation-claimed", ref,
                           {"operator": operator, "original_operator": delegation["operator"]})
        return self.get(ref, now)

    def reclaim(self, raw, now):
        data = mapping(raw, "回收委托", ("delegation", "operator"))
        ref = identifier(data["delegation"], "委托号")
        operator = identifier(data["operator"], "接班人")
        delegation = self._require(ref)
        if delegation["state"] == "reclaimed":
            if delegation["reclaim_operator"] == operator:
                return self.get(ref, now)
            reject("delegation-reclaimed", "委托已经回收")
        if delegation["claim_operator"] != operator:
            reject("delegation-claim", "只有实际申领该委托的接班人可以回收")
        pending = []
        for zone in delegation["districts"]:
            rows = self.store.all(
                "SELECT id,status FROM local_actions WHERE delegation=? AND district=?",
                (ref, zone),
            )
            unfinished = [row["id"] for row in rows if row["status"] != "returned"]
            if unfinished and not self._confirmed_return(ref, zone):
                pending.append({"district": zone, "actions": unfinished})
        if pending:
            reject("takeover-not-returned",
                   f"尚有区域未按最新实物接回：{json.dumps(pending, ensure_ascii=False)}")
        self.db.execute(
            "UPDATE delegations SET state='reclaimed',reclaim_operator=?,reclaimed=? WHERE id=?",
            (operator, now, ref),
        )
        self.store.log(now, "delegation-reclaimed", ref, {"operator": operator})
        return self.get(ref, now)

    # ------------------------------------------------------------------ 本地反馈采信

    def observe_packet(self, report, now):
        data = report["data"]
        ref = data["delegation"]
        local_id = identifier(data["local_action"], "本地动作号")
        row = self.store.one("SELECT * FROM delegations WHERE id=?", (ref,))
        if row is None:
            reject("unknown-delegation", f"没有委托 {ref}")
        delegation = self.store.decoded("delegations", row)
        device = self.site.device(report["device"])
        zone_id = device.owner
        zone = self.site.district(zone_id)
        if device.role != "selector" or report["device"] != zone.selector:
            reject("delegation-scope", "离线接管回报必须来自该区域的切换装置")
        if zone_id not in delegation["districts"]:
            reject("delegation-scope", f"委托 {ref} 约定可管区域不含 {zone_id}")
        if delegation["state"] == "reclaimed":
            reject("delegation-reclaimed", "委托已回收，旧权限不能再产生动作")
        if not device.local_takeover:
            reject("takeover-unsupported",
                   f"{device.id} 不能隔离中心旧命令影响，不具备离线按新权限动作的条件")
        action = data.get("action")
        if action is None:
            action = "close" if data.get("position") is None and data.get("target") is None else "open"
        choice(action, "本地动作", LOCAL_ACTIONS)
        if action not in delegation["actions"]:
            reject("delegation-action", f"委托 {ref} 未允许实际动作 {action}")
        amount = data.get("amount")
        if amount is None:
            reject("delegation-power", "本地动作回报必须给出功率")
        if not delegation["power_low"] <= amount <= delegation["power_high"]:
            reject("delegation-power",
                   f"功率 {amount} 超出委托范围 [{delegation['power_low']},{delegation['power_high']}]")
        captured = report["captured"]
        if captured > delegation["expires"]:
            reject("delegation-expired",
                   f"本地采集时刻 {captured} 晚于委托设备本地到期时刻 {delegation['expires']}")
        target = data.get("target")
        if action == "open":
            if target is None:
                target = data.get("position")
            if target is None:
                reject("delegation-action", "开阀动作必须给出目标热源")
            self.site.route(target, zone_id)
        else:
            target = None

        existing = self.store.one(
            "SELECT * FROM local_actions WHERE delegation=? AND id=?", (ref, local_id))
        feedback = json.loads(existing["feedback"]) if existing else []
        if report["id"] not in feedback:
            feedback.append(report["id"])
        if existing and (existing["district"], existing["device"], existing["action"],
                        existing["target"]) != (zone_id, report["device"], action, target):
            reject("local-action-conflict", "同一本地动作号的区域、装置、动作或目标不一致")

        stage = data["result"]
        proof = existing["proof"] if existing else None
        reason = existing["reason"] if existing else ""
        if stage == "rejected":
            status, proof, reason = "rejected", report["id"], "device-rejected"
        elif stage == "accepted":
            status, reason = "unknown", "accepted-without-final-proof"
        else:
            matched = data["settled"] and (
                (action == "close" and data["position"] is None)
                or (action == "open" and data["position"] == target))
            latest = self._latest_observation(report["device"], now)
            is_latest = latest is not None and latest["id"] == report["id"]
            if matched and is_latest:
                status, proof, reason = "proved", report["id"], ""
            elif not matched:
                status, proof, reason = "unknown", proof or report["id"], "unproved-position"
            else:
                status, proof, reason = "unknown", proof or report["id"], "superseded-position"

        if existing:
            self.db.execute(
                """UPDATE local_actions SET amount=?,captured=?,arrived=?,stage=?,status=?,
                       proof=?,reason=?,feedback=? WHERE delegation=? AND id=?""",
                (amount, captured, now, stage, status, proof, reason, canonical(feedback), ref, local_id))
        else:
            self.db.execute(
                """INSERT INTO local_actions(delegation,id,district,device,operator,action,target,
                       amount,captured,arrived,stage,status,proof,reason,feedback)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (ref, local_id, zone_id, report["device"], delegation["operator"], action, target,
                 amount, captured, now, stage, status, proof, reason, canonical(feedback)))
        self.store.log(now, "local-action", f"{ref}:{local_id}",
                       {"delegation": ref, "district": zone_id, "action": action, "target": target,
                        "amount": amount, "stage": stage, "status": status, "proof": proof,
                        "reason": reason, "captured": captured, "packet": report["id"]})
        action_view = self._action_view(self.store.one(
            "SELECT * FROM local_actions WHERE delegation=? AND id=?", (ref, local_id)))
        return {
            "delegation": ref,
            "action": action_view,
            "authority_at_capture": {
                "captured": captured,
                "expires": delegation["expires"],
                "power_range": [delegation["power_low"], delegation["power_high"]],
                "checks": {"delegation_active": True, "district_in_scope": True,
                           "device_capable": True, "action_allowed": True,
                           "power_in_range": True, "locally_valid": True},
            },
            "capacity_hold": self._hold_snapshot(action_view),
        }

    # ------------------------------------------------------------------ 归还与恢复中心办理

    def restore(self, raw, now):
        data = mapping(raw, "区域接回",
                       ("delegation", "district", "operator", "observation"),
                       ("booking", "adjudicate"))
        ref = identifier(data["delegation"], "委托号")
        zone = self.site.district(identifier(data["district"], "换热区"))
        operator = identifier(data["operator"], "接班人")
        chosen = identifier(data["observation"], "当前阀位凭据")
        adjudicate = data.get("adjudicate")
        if adjudicate is not None:
            choice(adjudicate, "待核裁定", ("confirmed",))
        delegation = self._require(ref)
        if delegation["state"] == "reclaimed":
            reject("delegation-reclaimed", "委托已回收")
        if zone.id not in delegation["districts"]:
            reject("delegation-scope", f"委托 {ref} 未覆盖区域 {zone.id}")
        if delegation["claim_operator"] != operator:
            reject("delegation-claim", "接班人须先实际申领委托，再核对实物并办理接回")

        current, evidence = self.telemetry.selector(zone, now)
        evidence.require()
        if current is None or current["id"] != chosen or not current["data"]["settled"]:
            reject("reconciliation-proof",
                   "需要本次核对的最新实稳回证；旧同代回证不能重新当作当前开关依据")
        packet = self.telemetry.packet(chosen)
        if packet["device"] != zone.selector:
            reject("reconciliation-proof", "回证不属于该区域的切换装置")
        if current["data"].get("authority") != "center":
            reject("authority-not-released",
                   "设备尚未回传 center 权限状态，不能确认其已停止接纳旧委托权限")

        order_state, order_detail = self._ordering(delegation, zone, current)
        if order_state == "ambiguous" and adjudicate != "confirmed":
            self._upsert_return(ref, zone.id, operator, now, chosen, current, None,
                                "ambiguous", "pending-review", order_detail)
            self.store.log(now, "takeover-review", f"{ref}:{zone.id}",
                           {"observation": chosen, **order_detail})
            return {"state": "pending-review", "delegation": ref, "district": zone.id,
                    "order": {"state": order_state, **order_detail},
                    "return": self._return_row(ref, zone.id),
                    "message": "中心旧命令与离线动作先后不明，已转待核；取得更新的实物回证后可裁定接回"}

        booking_id = None
        position = current["data"]["position"]
        if position is not None:
            route = self.site.route(position, zone.id)
            bspec = data.get("booking")
            if not isinstance(bspec, dict):
                reject("restore-booking", "实物仍接通热源，接回须同时提交覆盖当前实物的中心预约")
            booking_id = self._adopt_booking(bspec, zone, route, now)
            moment = max(self.commitments.get(booking_id)["start"], current["captured"])
            self.control._close_interval(zone.id, moment, chosen)
            duplicate = self.store.one(
                "SELECT 1 AS hit FROM route_intervals WHERE district=? AND start=? AND booking=?",
                (zone.id, moment, booking_id))
            if duplicate:
                reject("position-overlap", "同刻同预约已办理过物理供热，须等待更新的观察")
            self.db.execute(
                """INSERT INTO route_intervals(district,plant,start,booking,opened_by)
                   VALUES(?,?,?,?,?)""",
                (zone.id, position, moment, booking_id, chosen))
        else:
            self.control._close_interval(zone.id, current["captured"], chosen)

        self._settle_center_transfers(zone.id, chosen, now)
        self.db.execute(
            """UPDATE local_actions SET status='returned'
               WHERE delegation=? AND district=?
                 AND status IN ('unknown','proved','rejected')""",
            (ref, zone.id))
        final_order = "ambiguous-adjudicated" if order_state == "ambiguous" else order_state
        detail = {**order_detail, "adjudicated": adjudicate == "confirmed"}
        self._upsert_return(ref, zone.id, operator, now, chosen, current, booking_id,
                           final_order, "confirmed", detail)
        self.store.log(now, "takeover-returned", f"{ref}:{zone.id}",
                       {"observation": chosen, "position": position, "booking": booking_id,
                        "order": final_order})
        return {"state": "confirmed", "delegation": ref, "district": zone.id,
                "order": {"state": final_order, **detail}, "booking": booking_id,
                "return": self._return_row(ref, zone.id),
                "delegation_view": self.get(ref, now)}

    def _adopt_booking(self, bspec, zone, route, now):
        item = mapping(bspec, "接回预约",
                       ("id", "start", "end", "requested", "minimum", "temperature"))
        ref = identifier(item["id"], "预约号")
        if self.store.one("SELECT id FROM commitments WHERE id=?", (ref,)):
            reject("booking-exists", f"预约号已存在 {ref}")
        demand_raw = {
            "district": zone.id,
            "window": [integer(item["start"], "预约开始"), integer(item["end"], "预约结束")],
            "requested": integer(item["requested"], "申请功率", zone.critical_minimum),
            "minimum": integer(item["minimum"], "最低功率", zone.critical_minimum,
                               item["requested"]),
            "temperature": integer(item["temperature"], "最低供温",
                                   zone.minimum_temperature, 2000),
        }
        demand = self.commitments.parse_demand(demand_raw, now)
        quote = self.commitments.quote(demand_raw, now, ignore_takeover_districts={zone.id})
        if quote["decision"] == "overlap":
            reject("overlap", f"与同区预约 {quote['conflict']['id']} 重叠")
        result = next((o for o in quote["options"] if o["plant"] == route.plant), None)
        if result is None or result["decision"] not in ("full", "partial"):
            reject("restore-capacity",
                   f"接回路径 {route.plant}/{zone.id} 当前不可预留："
                   f"{result['decision'] if result else '无路径'}")
        if result["amount"] < demand.requested:
            reject("restore-capacity",
                   f"接回路径可用 {result['amount']} 小于最新实物功率 {demand.requested}")
        self.commitments.insert_booking(ref, demand, route, result, now)
        return ref

    def _ordering(self, delegation, zone, current):
        """比较原中心关阀回证与离线开阀回证的先后，给出可解释的裁定依据。"""
        close_packets = []
        for transfer in self.store.all("SELECT id FROM transfers WHERE district=?", (zone.id,)):
            commands = self.store.all(
                """SELECT observed_by FROM commands
                   WHERE transfer=? AND target IS NULL AND observed_by IS NOT NULL""",
                (transfer["id"],))
            for command in commands:
                packet = self.store.decoded(
                    "packets", self.store.one("SELECT * FROM packets WHERE id=?",
                                              (command["observed_by"],)))
                if (packet and packet["kind"] == "observation"
                        and packet["data"].get("result") == "executed"
                        and packet["data"].get("position") is None
                        and packet["data"].get("settled")):
                    close_packets.append(packet)
        local_packets = []
        actions = self.store.all(
            """SELECT proof FROM local_actions
               WHERE delegation=? AND district=? AND action='open'
                 AND status='proved' AND proof IS NOT NULL""",
            (delegation["id"], zone.id))
        for action in actions:
            packet = self.store.decoded(
                "packets", self.store.one("SELECT * FROM packets WHERE id=?", (action["proof"],)))
            if packet:
                local_packets.append(packet)
        latest_close = max(close_packets, key=lambda p: p["captured"], default=None)
        latest_local = max(local_packets, key=lambda p: p["captured"], default=None)
        detail = {"center_close_proof": latest_close["id"] if latest_close else None,
                  "local_open_proof": latest_local["id"] if latest_local else None}
        if latest_close and latest_local:
            if latest_close["captured"] == latest_local["captured"]:
                return "ambiguous", {**detail, "reason": "同一采集时刻无法判定先后"}
            if latest_close["captured"] > latest_local["captured"]:
                if current["data"]["position"] is None:
                    return "ordered", {**detail, "reason": "中心关阀回证晚于离线开阀且当前已关"}
                return "ambiguous", {**detail, "reason": "中心关阀动作的回证晚于离线开阀，可能覆盖"}
            return "ordered", {**detail, "reason": "离线开阀晚于中心关阀回证"}
        if latest_local and not latest_close:
            if self.site.device(zone.selector).local_takeover:
                return "isolated-clear", {
                    **detail, "reason": "中心关阀无最终回证；设备可隔离旧命令影响，离线状态可采信"}
            return "ambiguous", {**detail, "reason": "中心关阀结果缺失且设备无隔离能力"}
        return "ordered", {**detail, "reason": "没有相互冲突的动作回证"}

    # ------------------------------------------------------------------ 查询与容量视图

    def get(self, ref, now=None):
        row = self.store.one("SELECT * FROM delegations WHERE id=?", (ref,))
        if row is None:
            reject("unknown-delegation", f"没有委托 {ref}")
        delegation = self.store.decoded("delegations", row)
        delegation["local_actions"] = [
            self._action_view(a) for a in self.store.all(
                "SELECT * FROM local_actions WHERE delegation=? ORDER BY captured,id", (ref,))]
        delegation["returns"] = [
            self.store.decoded("takeover_returns", r) for r in self.store.all(
                "SELECT * FROM takeover_returns WHERE delegation=? ORDER BY at,district", (ref,))]
        if now is not None:
            delegation["expired"] = now >= delegation["expires"]
        return delegation

    def list(self, raw, now):
        fields = mapping(raw, "委托列表", optional=("district", "state", "limit"))
        district = identifier(fields["district"], "换热区") if "district" in fields else None
        if district is not None:
            self.site.district(district)
        state = choice(fields.get("state", "all"), "委托状态",
                       ("all", "active", "claimed", "reclaimed"))
        limit = integer(fields.get("limit", 100), "最大条数", 1, 200)
        result = []
        for row in self.store.all("SELECT id FROM delegations ORDER BY issued,id"):
            view = self.get(row["id"], now)
            if state != "all" and view["state"] != state:
                continue
            if district is not None and district not in view["districts"]:
                continue
            result.append(view)
            if len(result) >= limit:
                break
        return result

    def board(self, raw, now):
        fields = mapping(raw, "离线接管看板", optional=("delegation", "district"))
        if "delegation" in fields:
            return self.get(identifier(fields["delegation"], "委托号"), now)
        if "district" in fields:
            return self.district_summary(identifier(fields["district"], "换热区"), now)
        return {"as_of": now,
                "districts": [self.district_summary(zone.id, now)
                              for zone in sorted(self.site.districts.values(), key=lambda z: z.id)]}

    def district_summary(self, zone_id, now):
        self.site.district(zone_id)
        delegations = []
        for row in self.store.all("SELECT * FROM delegations ORDER BY issued,id"):
            view = self.store.decoded("delegations", dict(row))
            if zone_id in view["districts"]:
                delegations.append({
                    "id": view["id"], "state": view["state"], "operator": view["operator"],
                    "claim_operator": view["claim_operator"], "issued": view["issued"],
                    "expires": view["expires"], "expired": now >= view["expires"],
                    "power": [view["power_low"], view["power_high"]], "actions": view["actions"]})
        live = [d for d in delegations if d["state"] in ("active", "claimed")]
        actions = [self._action_view(row) for row in self.store.all(
            "SELECT * FROM local_actions WHERE district=? ORDER BY captured,id", (zone_id,))]
        return_row = self._latest_return(zone_id)
        if return_row is not None and return_row["state"] == "confirmed":
            status = "returned"
        elif return_row is not None and return_row["state"] == "pending-review":
            status = "review"
        elif any(a["status"] in ("unknown", "proved") for a in actions):
            status = "active"
        elif live:
            status = "granted"
        else:
            status = "none"
        return {"district": zone_id, "status": status, "delegations": delegations,
                "live_delegations": [d["id"] for d in live],
                "actions": actions, "return": return_row}

    def case_context(self, zone_id, delegation_id, now):
        delegation = self.get(delegation_id, now)
        if zone_id not in delegation["districts"]:
            reject("case-scope", f"委托 {delegation_id} 不属于换热区 {zone_id}")
        return_row = self._return_row(delegation_id, zone_id)
        if return_row and return_row["state"] == "confirmed":
            return {"flag": "takeover-returned", "delegation": delegation_id,
                    "return": return_row, "as_of": now}
        if return_row and return_row["state"] == "pending-review":
            return {"flag": "takeover-review", "delegation": delegation_id,
                    "return": return_row, "as_of": now}
        actions = [a for a in delegation["local_actions"] if a["district"] == zone_id]
        if any(a["status"] in ("unknown", "proved") for a in actions):
            return {"flag": "takeover-active", "delegation": delegation_id,
                    "actions": [{"id": a["id"], "status": a["status"], "stage": a["stage"]}
                                for a in actions], "as_of": now}
        return {"flag": "takeover-granted", "delegation": delegation_id,
                "operator": delegation["operator"], "claim_operator": delegation["claim_operator"],
                "as_of": now}

    def capacity_items(self):
        """未接回的离线动作占用；结果未知按委托功率上界做最坏情况计入。"""
        rows = self.store.all(
            """SELECT a.*, d.power_low AS power_low, d.power_high AS power_high
               FROM local_actions a JOIN delegations d ON d.id=a.delegation
               WHERE a.status IN ('unknown','proved') AND a.action='open'
               ORDER BY a.captured,a.id""")
        items = []
        for row in rows:
            uncertain = row["status"] == "unknown"
            items.append({
                "key": f"takeover:{row['delegation']}:{row['id']}",
                "delegation": row["delegation"], "action": row["id"],
                "district": row["district"], "plant": row["target"],
                "amount": row["power_high"] if uncertain else row["amount"],
                "actual_amount": row["amount"], "since": row["captured"],
                "kind": "offline-unknown" if uncertain else "offline-takeover",
                "status": row["status"]})
        return items

    def capacity_issues(self, now):
        loads = {}
        participants = {}

        def add(resource, key, amount, label):
            loads[resource] = loads.get(resource, 0) + amount
            participants.setdefault(resource, []).append({"key": key, "amount": amount, "label": label})

        for row in self.store.all(
                "SELECT * FROM commitments WHERE state='reserved' AND start<=? AND end>?", (now, now)):
            route = self.site.route(row["plant"], row["district"])
            label = {"booking": row["id"], "district": row["district"], "plant": row["plant"],
                     "kind": "reservation"}
            add(f"plant/{route.plant}", f"booking:{row['id']}", row["amount"], label)
            for pipe in route.pipes:
                add(f"pipe/{pipe}", f"booking:{row['id']}", row["amount"], label)
        for row in self.store.all(
                """SELECT b.* FROM route_intervals r JOIN commitments b ON b.id=r.booking
                   WHERE r.end IS NULL AND b.end<=?""", (now,)):
            route = self.site.route(row["plant"], row["district"])
            label = {"booking": row["id"], "district": row["district"], "plant": row["plant"],
                     "kind": "physical-overrun"}
            add(f"plant/{route.plant}", f"interval:{row['id']}", row["amount"], label)
            for pipe in route.pipes:
                add(f"pipe/{pipe}", f"interval:{row['id']}", row["amount"], label)
        for item in self.capacity_items():
            if item["since"] > now:
                continue
            route = self.site.route(item["plant"], item["district"])
            label = {"booking": item["key"], "district": item["district"], "plant": item["plant"],
                     "kind": item["kind"]}
            add(f"plant/{route.plant}", item["key"], item["amount"], label)
            for pipe in route.pipes:
                add(f"pipe/{pipe}", item["key"], item["amount"], label)

        issues = []
        for plant in self.site.plants.values():
            resource = f"plant/{plant.id}"
            if loads.get(resource, 0) > plant.capacity:
                issues.append({"kind": "takeover-capacity-exceeded", "resource": resource,
                               "load": loads[resource], "capacity": plant.capacity,
                               "participants": participants[resource]})
        for pipe in self.site.pipes.values():
            resource = f"pipe/{pipe.id}"
            if loads.get(resource, 0) > pipe.capacity:
                issues.append({"kind": "takeover-capacity-exceeded", "resource": resource,
                               "load": loads[resource], "capacity": pipe.capacity,
                               "participants": participants[resource]})
        for row in self.store.all(
                "SELECT delegation,district,state FROM takeover_returns WHERE state='pending-review'"):
            issues.append({"kind": "takeover-review-pending",
                           "delegation": row["delegation"], "district": row["district"]})
        for row in self.store.all(
                "SELECT delegation,id,district,reason FROM local_actions WHERE status='unknown'"):
            issues.append({"kind": "takeover-result-unknown", "delegation": row["delegation"],
                           "action": row["id"], "district": row["district"], "reason": row["reason"]})
        for row in self.store.all(
                """SELECT t.* FROM takeover_returns t WHERE t.state='confirmed'
                   AND t.position IS NOT NULL AND t.booking IS NOT NULL
                   AND NOT EXISTS (SELECT 1 FROM route_intervals r
                       WHERE r.district=t.district AND r.booking=t.booking AND r.start=t.at)"""):
            issues.append({"kind": "takeover-return-missing-interval",
                           "delegation": row["delegation"], "district": row["district"],
                           "booking": row["booking"]})
        return issues

    # ------------------------------------------------------------------ 内部 helpers

    def _require(self, ref):
        row = self.store.one("SELECT * FROM delegations WHERE id=?", (ref,))
        if row is None:
            reject("unknown-delegation", f"没有委托 {ref}")
        return self.store.decoded("delegations", row)

    def _action_view(self, row):
        view = self.store.decoded("local_actions", dict(row))
        delegation = self.store.one("SELECT * FROM delegations WHERE id=?", (view["delegation"],))
        view["authority_at_capture"] = {
            "captured": view["captured"],
            "expires": delegation["expires"],
            "power_range": [delegation["power_low"], delegation["power_high"]],
            "district_in_scope": view["district"] in json.loads(delegation["districts"]),
            "action_allowed": view["action"] in json.loads(delegation["actions"]),
            "power_in_range": delegation["power_low"] <= view["amount"] <= delegation["power_high"],
            "locally_valid": view["captured"] <= delegation["expires"],
        }
        view["executed"] = view["status"] in ("proved", "returned") and view["stage"] == "executed"
        view["result_unknown"] = view["status"] == "unknown"
        return view

    def _hold_snapshot(self, action_view):
        if action_view["status"] not in ("unknown", "proved") or action_view["action"] != "open":
            return None
        uncertain = action_view["status"] == "unknown"
        delegation = self.store.one(
            "SELECT power_high FROM delegations WHERE id=?", (action_view["delegation"],))
        return {"district": action_view["district"], "plant": action_view["target"],
                "counted_amount": delegation["power_high"] if uncertain else action_view["amount"],
                "worst_case": uncertain,
                "kind": "offline-unknown" if uncertain else "offline-takeover"}

    def _latest_observation(self, device_id, now):
        return self.store.one(
            """SELECT * FROM packets WHERE device=? AND kind='observation'
               AND COALESCE(json_extract(data,'$.result'),'')!='accepted'
               AND captured<=? ORDER BY captured DESC,rowid DESC LIMIT 1""",
            (device_id, now))

    def _return_row(self, delegation, district):
        row = self.store.one(
            "SELECT * FROM takeover_returns WHERE delegation=? AND district=?", (delegation, district))
        return self.store.decoded("takeover_returns", row) if row else None

    def _latest_return(self, district):
        row = self.store.one(
            "SELECT * FROM takeover_returns WHERE district=? ORDER BY at DESC,rowid DESC LIMIT 1",
            (district,))
        return self.store.decoded("takeover_returns", row) if row else None

    def _confirmed_return(self, delegation, district):
        row = self.store.one(
            "SELECT state FROM takeover_returns WHERE delegation=? AND district=?",
            (delegation, district))
        return row is not None and row["state"] == "confirmed"

    def _settle_center_transfers(self, district, proof, now):
        """接回确认后，把该区域未结的中心换源/停供任务按实物接回办结。

        旧中心命令与离线动作的先后已在 restore 中裁定；仍处于 closing/opening/
        blocked 的中心任务被离线接回取代，转 abandoned 并保留回证与审计。
        """
        rows = self.store.all(
            "SELECT id,state,reason,proof FROM transfers WHERE district=? "
            "AND state IN ('closing','opening','blocked')", (district,))
        for row in rows:
            proofs = json.loads(row["proof"])
            if proof not in proofs:
                proofs.append(proof)
            self.db.execute(
                "UPDATE transfers SET state='abandoned',reason='takeover-returned',proof=? WHERE id=?",
                (canonical(proofs), row["id"]))
            self.store.log(now, "transfer-superseded-by-takeover", row["id"],
                           {"previous_state": row["state"], "previous_reason": row["reason"],
                            "proof": proof, "district": district})

    def _upsert_return(self, delegation, district, operator, now, observation, current,
                       booking, order_state, state, detail):
        position = current["data"]["position"] if current is not None else None
        self.db.execute(
            """INSERT INTO takeover_returns(delegation,district,operator,at,observation,position,
                   booking,order_state,state,detail)
               VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(delegation,district) DO UPDATE SET operator=excluded.operator,
                   at=excluded.at,observation=excluded.observation,position=excluded.position,
                   booking=excluded.booking,order_state=excluded.order_state,state=excluded.state,
                   detail=excluded.detail""",
            (delegation, district, operator, now, observation, position, booking,
             order_state, state, canonical(detail)))
