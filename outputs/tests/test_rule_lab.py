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
    c.score_fin_p = rng.random(n)
    # 가짜 규칙용 가격: 날짜 i 의 종가 = 100 + i, 진입일 시가 100
    c._dates = np.array([str(20210101 + i) for i in range(n + 40)])
    c._Cv = np.tile((100.0 + np.arange(n + 40))[:, None], (1, n))
    c._Ov = c._Cv - 0.5
    c.nowc_exit, c.nowc_net = c.exit.copy(), c.net.copy()
    c.nowo_exit, c.nowo_net = c.exit.copy(), c.net.copy()
    c.nowc_exit[7], c.nowc_net[7] = c.entry[7] + 1, -2.0
    c.nowo_exit[7], c.nowo_net[7] = c.entry[7] + 2, -3.0
    c._cost = lambda d: 0.0
    c._ext_days = 10
    c._ie = np.arange(n)
    c._ix = np.arange(n) + 3
    c._j = np.arange(n)
    c._o = np.full(n, 100.0)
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
    assert set(r["disc_buy_skip"]) >= {"base0", "rule0", "d0", "d_mean", "d_pos", "p_mean", "adj_mean", "adj0"}
    assert r["none"]["p_mean"] == 0 and r["none"]["adj_mean"] == 0
    a = r["disc_buy_skip"]
    assert abs(a["adj_mean"] - (a["d_mean"] - a["p_mean"])) < 0.02


def test_fake_arms_same_count():
    c = _ctx()
    rng = np.random.default_rng(3)
    _, _, _, _, _, u = c.arm("disc_buy_skip", rng=rng)
    assert (~u).sum() == 3
    _, _, _, _, s, u = c.arm("disc_buy_bonus", rng=rng)
    assert (s > 999).sum() == 1 and u.all()
    _, x, _, n, _, _ = c.arm("disc_hold_sell", rng=rng)
    ch = x != c.exit
    i = int(np.flatnonzero(ch)[0])
    k = list(c._dates).index(str(x[i]))
    assert ch.sum() == 1 and c._ie[i] < k < c._ix[i] and abs(n[i] - k) < 1e-9   # 보유 중 어느 날 종가(100+k) − 시가 100
    _, x, _, n, _, _ = c.arm("disc_hold_ext", rng=rng)
    ch = np.flatnonzero(x != c.exit)
    assert len(ch) == 2 and all(abs(n[i] - (c._Cv[c._ix[i] + 10, i] - 100)) < 1e-9 for i in ch)
    _, _, _, _, _, u = c.arm("fin_skip", rng=rng)
    assert (~u).sum() == 2
    _, _, _, _, s, _ = c.arm("fin_score", rng=rng)
    assert np.allclose(s, c.score_fin_p)


def test_family_and_final_verdict():
    import pandas as pd
    assert RL.family("supply_rev_or_ma") == "supply_rev_or" and RL.family("h52w_for3d_mkt") == "h52w_for3d"
    assert RL.family("star_high_52w_20_filt") == "star_high_52w_20" and RL.family("breakout_5d_h10") == "breakout_5d"
    g = pd.DataFrame({"strategy": ["a", "a_mkt", "b", "c", "d"], "real": [True, False, False, False, False],
                      "d_mean": [2.0, 2.0, 2.0, 2.0, 2.0], "p_mean": [1.0, 1.0, 1.0, 1.0, 1.0],
                      "adj_mean": [1.0, 1.1, 0.9, 1.2, 0.8]})
    v = RL.final_verdict(g)
    assert v["verdict"] == "효과 있음" and v["family"]["n"] == 4 and v["real"]["a"]["adj"] == 1.0
    g["adj_mean"] = [1.0, 1.1, -0.9, 1.2, -0.8]
    assert RL.final_verdict(g)["verdict"] == "구별 안 됨"


def test_verdict():
    assert RL.verdict_over([1.0, 1.2, 0.8, 1.1])["verdict"] == "효과 있음"
    assert RL.verdict_over([-1.0, -1.2, -0.8, -1.1])["verdict"] == "해로움"
    assert RL.verdict_over([1.0, -1.0, 0.5, -0.4])["verdict"] == "구별 안 됨"
    assert "부족" in RL.verdict_over([1.0, 2.0])["verdict"]


def test_disc_hold_now_arms():
    """[§199] 보유 중 악재 공시 → 곧바로(그날 종가) / 다음 거래일 시가 · 가짜는 같은 수를 보유 중 아무 날."""
    c = _ctx()
    _, x, _, n, _, _ = c.arm("disc_hold_now_close")
    assert x[7] == c.entry[7] + 1 and n[7] == -2.0 and (x != c.exit).sum() == 1
    _, x, _, n, _, _ = c.arm("disc_hold_now_open")
    assert x[7] == c.entry[7] + 2 and n[7] == -3.0
    _, x, _, n, _, _ = c.arm("disc_hold_now_open", rng=np.random.default_rng(1))
    ch = np.flatnonzero(x != c.exit)
    assert len(ch) == 1
    i = ch[0]
    k = list(c._dates).index(str(x[i]))
    assert c._ie[i] < k <= c._ix[i] and abs(n[i] - (c._Ov[k, i] / 100 - 1) * 100) < 1e-9, "시가 기준"
    assert "disc_hold_now_close" in RL.RULE_NAMES and "disc_hold_now_open" in RL.RULE_NAMES
