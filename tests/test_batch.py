"""批量覆盖写合并：末条去重、池满跳过与重试、跨池回收、保留/撤回语义。"""

import unittest

from app import app, engine


class BatchWriteTest(unittest.TestCase):
    def setUp(self):
        engine.reset()
        self.client = app.test_client()

    # ---------------------------------------------------------------- helpers
    def state(self):
        return self.client.get("/api/state").get_json()

    def block(self, state, bid):
        return next(b for b in state["blocks"] if b["id"] == bid)

    def read(self, lpn):
        return self.client.get(f"/api/read?lpn={lpn}").get_json()

    def batch(self, entries, keep_partial=True):
        res = self.client.post(
            "/api/write-batch", json={"writes": entries, "keep_partial": keep_partial}
        )
        return res.status_code, res.get_json()

    def write_many(self, entries):
        return self.batch(entries, keep_partial=True)[1]

    def fill_normal(self):
        """用新普通页填满普通池，返回结果（不触发任何擦除）。"""
        return self.write_many(
            [{"lpn": 500 + i, "content": f"n-{500 + i}", "cold": False} for i in range(39)]
        )

    def pool_free(self, state, pool):
        return sum(b["free"] for b in state["blocks"] if b["pool"] == pool)

    # ---------------------------------------------------------------- 合并
    def test_same_page_keeps_last_record_and_order_follows_last_records(self):
        code, result = self.batch(
            [
                {"lpn": 1, "content": "cold-A", "cold": True},
                {"lpn": 2, "content": "normal-B", "cold": False},
                {"lpn": 1, "content": "cold-C", "cold": True},
            ]
        )
        self.assertEqual(code, 200)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["input"], 3)
        self.assertEqual(result["deduped"], 2)
        self.assertEqual(result["ignored"], 1)
        # 末条 L1 位于第二条之后，所以顺序为 L2 → L1
        self.assertEqual([p["lpn"] for p in result["landed"]], [2, 1])
        self.assertEqual(self.read(1)["content"], "cold-C")
        self.assertEqual(self.read(2)["content"], "normal-B")

    def test_repeated_overwrite_writes_one_physical_page(self):
        seq_before = self.state()["stats"]["physical_writes"]
        code, result = self.batch(
            [
                {"lpn": 7, "content": "v1", "cold": True},
                {"lpn": 7, "content": "v2", "cold": True},
                {"lpn": 7, "content": "v3", "cold": True},
            ]
        )
        self.assertEqual(code, 200)
        self.assertEqual(result["deduped"], 1)
        self.assertEqual(result["ignored"], 2)
        self.assertEqual(result["writes_delta"], 1)
        self.assertEqual(result["erases_delta"], 0)
        self.assertEqual(
            self.state()["stats"]["physical_writes"] - seq_before, 1
        )
        self.assertEqual(self.read(7)["content"], "v3")
        page = self.read(7)
        land = result["landed"][0]
        self.assertEqual((land["block"], land["page"]), (page["block"], page["page"]))
        # 覆盖写仍会让旧物理页失效
        old_block = self.block(self.state(), "B01")
        self.assertEqual(old_block["obsolete"], 1)

    def test_cold_and_normal_writes_follow_existing_pool_rules(self):
        code, result = self.batch(
            [
                {"lpn": 300, "content": "新冷页", "cold": True},
                {"lpn": 301, "content": "新热页", "cold": False},
                {"lpn": 101, "content": "覆盖普通页", "cold": False},
                {"lpn": 1, "content": "覆盖冷页", "cold": True},
            ],
            keep_partial=False,
        )
        self.assertEqual(code, 200)
        self.assertEqual(result["status"], "success")
        by_lpn = {p["lpn"]: p for p in result["landed"]}
        # 冷数据落冷数据池里擦除次数最高的块 B03；普通数据落普通池最低的 B08
        self.assertEqual(by_lpn[300]["block"], "B03")
        self.assertEqual(by_lpn[301]["block"], "B08")
        self.assertEqual(self.read(101)["block"], "B08")
        self.assertEqual(self.read(1)["block"], "B03")
        # 覆盖目标的原页被标记为无效
        state = self.state()
        self.assertEqual(self.block(state, "B07")["obsolete"], 1)
        self.assertEqual(self.block(state, "B00")["obsolete"], 1)

    # ---------------------------------------------------------------- 池满
    def test_pool_full_skips_page_and_writes_the_rest(self):
        self.fill_normal()
        self.assertEqual(self.pool_free(self.state(), "normal"), 0)
        code, result = self.batch(
            [
                {"lpn": 600, "content": "普通写不下", "cold": False},
                {"lpn": 601, "content": "冷数据照常写", "cold": True},
                {"lpn": 602, "content": "冷数据照常写", "cold": True},
            ],
            keep_partial=True,
        )
        self.assertEqual(code, 409)
        self.assertEqual(result["status"], "partial")
        self.assertEqual([p["lpn"] for p in result["landed"]], [601, 602])
        self.assertEqual([p["lpn"] for p in result["missing"]], [600])
        self.assertEqual(result["missing"][0]["reason"], "普通写入池没有可用空页")
        self.assertFalse(self.read(600)["found"])
        self.assertEqual(self.read(601)["content"], "冷数据照常写")

    def test_cross_pool_overwrite_makes_block_reclaimable_then_retry_succeeds(self):
        self.fill_normal()
        self.assertEqual(self.pool_free(self.state(), "normal"), 0)
        # 首轮：L600（普通）受阻；随后把 B08 的 8 个普通页以冷数据覆盖，
        # 让 B08 变成零有效页块（跨池覆盖），重试轮即可回收 B08 给 L600 用。
        entries = [{"lpn": 600, "content": "受阻后重试成功", "cold": False}]
        entries += [
            {"lpn": 500 + i, "content": f"c-{500 + i}", "cold": True} for i in range(8)
        ]
        code, result = self.batch(entries, keep_partial=True)
        self.assertEqual(code, 200)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["erases_delta"], 1)
        self.assertEqual(result["reclaimed"], ["B08"])
        self.assertEqual(result["rounds"][0]["pages"][0]["result"], "blocked")
        self.assertEqual(result["rounds"][-1]["pages"][0]["result"], "written")
        b08 = self.block(self.state(), "B08")
        self.assertEqual(b08["erase"], 35)
        self.assertEqual(b08["valid"], 1)
        self.assertEqual(self.read(600)["block"], "B08")
        self.assertEqual(self.read(600)["content"], "受阻后重试成功")

    def test_retries_stop_when_a_round_makes_no_progress(self):
        self.fill_normal()
        entries = [{"lpn": 600, "content": "始终写不下", "cold": False}]
        entries += [
            {"lpn": 500 + i, "content": f"c-{500 + i}", "cold": True} for i in range(7)
        ]
        code, result = self.batch(entries, keep_partial=False)
        self.assertEqual(code, 409)
        self.assertEqual(result["status"], "aborted")
        # 第一轮 L600 受阻后仍写入 7 页冷数据；B08 还剩 1 个有效页，无法回收，
        # 第二轮再试仍无新页写成，重试随之停止（最后一条记录即那一整轮）。
        self.assertEqual(len(result["rounds"]), 2)
        self.assertEqual(result["rounds"][0]["pages"][0]["result"], "blocked")
        self.assertEqual(
            [p["result"] for p in result["rounds"][-1]["pages"]], ["blocked"]
        )

    # ---------------------------------------------------------------- 收尾
    def test_keep_partial_leaves_unwritten_page_untouched(self):
        self.fill_normal()
        entries = [{"lpn": 600 + i, "content": f"n2-{600 + i}", "cold": False} for i in range(9)]
        entries += [
            {"lpn": 500 + i, "content": f"c-{500 + i}", "cold": True} for i in range(8)
        ]
        code, result = self.batch(entries, keep_partial=True)
        self.assertEqual(code, 409)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(result["landed"]), 16)
        self.assertEqual([p["lpn"] for p in result["missing"]], [608])
        self.assertFalse(self.read(608)["found"])
        # 已写成的页确实落盘
        self.assertEqual(self.read(500)["content"], "c-500")
        self.assertEqual(self.read(607)["block"], "B08")

    def test_abort_restores_everything_including_reclaimed_block(self):
        self.fill_normal()
        before = self.state()
        before_pages = {
            lpn: (self.read(lpn)["block"], self.read(lpn)["page"], self.read(lpn)["content"])
            for lpn in range(500, 508)
        }
        before_erase = self.block(before, "B08")["erase"]
        before_writes = before["stats"]["physical_writes"]

        entries = [{"lpn": 600 + i, "content": f"n2-{600 + i}", "cold": False} for i in range(9)]
        entries += [
            {"lpn": 500 + i, "content": f"c-{500 + i}", "cold": True} for i in range(8)
        ]
        code, result = self.batch(entries, keep_partial=False)
        self.assertEqual(code, 409)
        self.assertEqual(result["status"], "aborted")
        self.assertEqual(result["landed"], [])
        self.assertEqual(result["writes_delta"], 0)
        self.assertEqual(result["erases_delta"], 0)
        self.assertEqual(result["reclaimed"], [], "撤回的擦除不应记为回收")
        self.assertEqual([p["lpn"] for p in result["missing"]], [608])

        after = self.state()
        self.assertEqual(self.block(after, "B08")["erase"], before_erase)
        self.assertEqual(self.block(after, "B08")["valid"], 8)
        self.assertEqual(self.block(after, "B08")["obsolete"], 0)
        self.assertEqual(
            after["stats"]["physical_writes"], before_writes, "撤回后累计物理写不应增加"
        )
        for lpn, expected in before_pages.items():
            page = self.read(lpn)
            self.assertEqual((page["block"], page["page"], page["content"]), expected)
        self.assertFalse(self.read(600)["found"])
        self.assertFalse(self.read(608)["found"])
        # 上述 8 页在批前有效、批中被覆盖；批量写入经快照恢复。
        self.assertEqual(self.block(after, "B03")["obsolete"], 0)

    def test_abort_restores_old_page_of_blocked_overwrite(self):
        self.fill_normal()
        old = self.read(500)
        code, result = self.batch(
            [{"lpn": 500, "content": "覆盖但无空页", "cold": False}], keep_partial=False
        )
        self.assertEqual(code, 409)
        self.assertEqual(result["status"], "aborted")
        self.assertEqual(result["missing"][0]["pre"]["block"], old["block"])
        page = self.read(500)
        self.assertEqual(
            (page["block"], page["page"], page["content"]),
            (old["block"], old["page"], old["content"]),
        )
        self.assertEqual(self.block(self.state(), "B08")["valid"], 8)

    def test_abort_rolls_back_erase_triggered_in_retry_round(self):
        self.fill_normal()
        # B08 全部被冷数据覆盖后成为可回收块；重试轮会先擦 B08 写 L600，
        # 但 L601 仍写不下，整批撤回必须把 B08 的页和擦除计数一并还原。
        entries = [{"lpn": 600 + i, "content": f"n2-{600 + i}", "cold": False} for i in range(9)]
        entries += [
            {"lpn": 500 + i, "content": f"c-{500 + i}", "cold": True} for i in range(8)
        ]
        code, result = self.batch(entries, keep_partial=False)
        self.assertEqual(result["status"], "aborted")
        b08 = self.block(self.state(), "B08")
        self.assertEqual(b08["erase"], 34)
        self.assertEqual(b08["valid"], 8)
        self.assertEqual(
            [self.read(500 + i)["content"] for i in range(8)],
            [f"n-{500 + i}" for i in range(8)],
        )

    # ---------------------------------------------------------------- 接口
    def test_batch_validation_and_state_exposure(self):
        res = self.client.post("/api/write-batch", json={"writes": []})
        self.assertEqual(res.status_code, 400)
        res = self.client.post(
            "/api/write-batch", json={"writes": [{"lpn": -1, "content": "x"}]}
        )
        self.assertEqual(res.status_code, 400)
        res = self.client.post(
            "/api/write-batch", json={"writes": [{"lpn": "x", "content": "x"}]}
        )
        self.assertEqual(res.status_code, 400)
        res = self.client.post(
            "/api/write-batch", json={"writes": [{"lpn": 3, "content": "   "}]}
        )
        self.assertEqual(res.status_code, 400)
        res = self.client.post("/api/write-batch", json=[{"lpn": 3, "content": "裸数组也行"}])
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.read(3)["content"], "裸数组也行")
        state = self.state()
        self.assertEqual(state["last_batch"]["status"], "success")
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn("批量覆盖写合并", html)

    def test_reset_clears_last_batch(self):
        self.batch([{"lpn": 1, "content": "x", "cold": True}])
        self.client.post("/api/reset")
        self.assertIsNone(self.state()["last_batch"])
        self.assertEqual(self.block(self.state(), "B00")["valid"], 6)


if __name__ == "__main__":
    unittest.main()
