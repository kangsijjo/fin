# -*- coding: utf-8 -*-
"""[§188] rule_lab — 계좌·규칙 적용·짝지은 비교·판정."""
import numpy as np

import rule_lab as RL


def _ctx(n=40, seed=0):
    rng = np.random.default_rng(seed)
    c = object.__new__(RL.Ctx)
    days = np.array([20210104 + (i // 4) for i in range(n)], np.int64)
    c.code = np.array([f"{i:06d}" for i in range(n)], object)
    c.sig = (days - 1).astype(str)
    c.entry = days
    c.exit = days + 3
    c.net = rng.normal(1, 3, n)
    c.score = rng.random(n)
    c.score_fin = rng.random(n)
    c.keys = np.array([f"{a}|{b}" for a, b in zip(c.code, c.sig)], object)
    c.buy_disc = np.zeros(n, int)
    c.buy_disc[:3] = -1
    c.buy_disc[3] = 1
    c.sell_exit, c.sell_net = c.exit.copy(), c.net.copy()
    c.sell_exit[5], c.sell_net[5] = c.entry[5] + 1, -0.5
    c.ext_exit, c.ext_net = c.exit.copy(), c.net.copy()
    c.ext_exit[5], c.ext_net[5] = c.entry[5] + 9, 7.0
    c.ext_exit[6], c.ext_net[6] = c.entry[6] + 9, 4.0
    c.fin_bad = np.zeros(n, bool)
    c.fin_bad[10:12] = True
    return c


def test_account_and_cagr():
    yv = RL.account([20210104, 20210104, 20220104], [20210110, 20210110, 20220110], ["A", "B", "A"],
                    [10.0, -10.0, 5.0], np.array([2.0, 1.0, 1.0]), slots=1)
    assert abs(yv[2021][0] - 10.0) < 1e-9 and yv[2021][2] == 1         # 칸 1개 → 점수 높은 A 만
    assert abs(yv[2022][0] - 5.0) < 1e-9
    assert abs(RL.cagr(yv) - ((1.1 * 1.05) ** 0.5 - 1) * 100) < 1e-9
    assert RL.account([], [], [], [], np.array([])) == {}


def test_arm_rules():
    c = _ctx()
    e, x, cd, n, s, u = c.arm("disc_buy_skip")
    assert (~u).sum() == 3 and u[3]
    _, x, _, n, _, _ = c.arm("disc_hold_sell")
    assert x[5] == c.entry[5] + 1 and n[5] == -0.5 and x[6] == c.exit[6]
    _, x, _, n, _, _ = c.arm("disc_hold_ext")
    assert x[6] == c.entry[6] + 9 and n[5] == 7.0
    _, x, _, n, s, u = c.arm("disc_virtual")             # 매도가 연장을 이김
    assert n[5] == -0.5 and n[6] == 4.0 and (~u).sum() == 3 and s[3] > 999
    _, _, _, _, s, _ = c.arm("fin_score")
    assert np.allclose(s, c.score_fin)
    _, _, _, _, _, u = c.arm("fin_skip")
    assert (~u).sum() == 2
    _, x, _, n, s, u = c.arm("none")
    assert u.all() and np.allclose(n, c.net) and np.allclose(s, c.score)


def test_compare_paired():
    c = _ctx(80, seed=1)
    r = RL.compare(c, ["none", "disc_buy_skip"], perturb=4)
    assert r["none"]["d0"] == 0 and r["none"]["d_mean"] == 0          # 같은 장부면 차이 0 — 짝짓기 확인
    assert set(r["disc_buy_skip"]) >= {"base0", "rule0", "d0", "d_mean", "d_pos"}


def test_verdict():
    assert RL.verdict_over([1.0, 1.2, 0.8, 1.1])["verdict"] == "효과 있음"
    assert RL.verdict_over([-1.0, -1.2, -0.8, -1.1])["verdict"] == "해로움"
    assert RL.verdict_over([1.0, -1.0, 0.5, -0.4])["verdict"] == "구별 안 됨"
    assert "부족" in RL.verdict_over([1.0, 2.0])["verdict"]
