"""Build the ESPN fantasy football dashboard for GitHub Pages.

Run with: python expected_wins.py

League scores and roster data are public. ESPN_S2 and SWID environment
variables are optional for the dashboard, but ESPN's transaction history may
require them for complete trade records. Never put cookie values in this file.
"""
from __future__ import annotations

import json
import math
import os
import importlib
import random
from collections import Counter
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
from espn_api.football import League
from scoring_model import merge_scoring_history, participated_week, player_progress, player_score_model, sample_team_scores, score_density, central_score_interval
from trade_calculator import build_trade_calculator
from playoff_scenarios import build_scenarios

LEAGUE_ID = 509033444
YEAR = 2026
MULTIVERSE_SIMULATIONS = 20000
ROOT = Path(__file__).resolve().parent
GROUPS = ["QB", "RB", "WR", "TE", "K", "DEF"]
POSITIONS = {"QB": "QB", "RB": "RB", "WR": "WR", "TE": "TE", "K": "K", "D/ST": "DEF"}
SOURCES = ["Drafted", "Traded", "Waivers"]
SOURCE_MAP = {
    "DRAFT": "Drafted", "DRAFTED": "Drafted",
    "DRAFT_PICK": "Drafted", "DRAFTPICK": "Drafted",
    "TRADE": "Traded", "TRADED": "Traded",
    "WAIVER": "Waivers", "WAIVERS": "Waivers", "WAIVER_WIRE": "Waivers",
    "WAIVERS_TRADITIONAL": "Waivers", "WAIVERS_ROLLING": "Waivers",
    "WAIVERS_FAAB": "Waivers", "FREE_AGENT": "Waivers",
    "FREEAGENT": "Waivers", "FREE_AGENCY": "Waivers",
    "FREEAGENCY": "Waivers", "FREE_AGENT_ACQUISITION": "Waivers",
    "FA": "Waivers", "ADD": "Waivers",
}


def _safe_float(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _fit_projection_ratio_model(weekly_rows):
    """Fit positive actual/projection ratios with empirical nonpositive outcomes."""
    pairs = []
    for row in weekly_rows or []:
        actual = row.get("score")
        projected = row.get("projected")
        if actual is None or projected is None:
            continue
        actual, projected = _safe_float(actual), _safe_float(projected)
        if projected <= 0:
            continue
        pairs.append((actual / projected, projected))

    positive = [ratio for ratio, _ in pairs if ratio > 0]
    nonpositive = [ratio for ratio, _ in pairs if ratio <= 0]
    if len(positive) < 2:
        return None

    log_ratios = [math.log(ratio) for ratio in positive]
    log_mean = sum(log_ratios) / len(log_ratios)
    log_variance = sum((value - log_mean) ** 2 for value in log_ratios) / (len(log_ratios) - 1)
    log_sd = math.sqrt(max(0.0, log_variance))
    positive_mean = math.exp(log_mean + 0.5 * log_variance)
    positive_variance = (
        (math.exp(log_variance) - 1) * math.exp(2 * log_mean + log_variance)
    )
    positive_second_moment = positive_variance + positive_mean ** 2

    positive_probability = len(positive) / len(pairs)
    nonpositive_probability = 1.0 - positive_probability
    nonpositive_mean = sum(nonpositive) / len(nonpositive) if nonpositive else 0.0
    nonpositive_second_moment = (
        sum(value ** 2 for value in nonpositive) / len(nonpositive) if nonpositive else 0.0
    )
    ratio_mean = positive_probability * positive_mean + nonpositive_probability * nonpositive_mean
    ratio_second_moment = (
        positive_probability * positive_second_moment
        + nonpositive_probability * nonpositive_second_moment
    )
    ratio_variance = max(0.0, ratio_second_moment - ratio_mean ** 2)

    projections = [projected for _, projected in pairs]
    mean_projection = sum(projections) / len(projections)
    mean_squared_projection = sum(value ** 2 for value in projections) / len(projections)
    residual_factor_mean = ratio_mean - 1.0
    residual_factor_second = ratio_second_moment - 2 * ratio_mean + 1.0
    projection_error_variance = max(
        0.0,
        mean_squared_projection * residual_factor_second
        - (mean_projection * residual_factor_mean) ** 2,
    )
    return {
        "log_mean": log_mean,
        "log_sd": log_sd,
        "positive_probability": positive_probability,
        "mean_ratio": ratio_mean,
        "sd_ratio": math.sqrt(ratio_variance),
        "projection_error_sd": math.sqrt(projection_error_variance),
        "projection_games": len(pairs),
        "positive_games": len(positive),
    }


def _projection_error_sd(weekly_rows, ratio_model):
    """Scale a fitted score/projection ratio model to one player's projections."""
    projections = [
        _safe_float(row.get("projected"))
        for row in weekly_rows or []
        if row.get("score") is not None and row.get("projected") is not None
        and _safe_float(row.get("projected")) > 0
    ]
    if not projections or not ratio_model:
        return None
    mean_projection = sum(projections) / len(projections)
    mean_squared_projection = sum(value ** 2 for value in projections) / len(projections)
    ratio_mean = float(ratio_model["mean_ratio"])
    ratio_second_moment = float(ratio_model["sd_ratio"]) ** 2 + ratio_mean ** 2
    residual_factor_mean = ratio_mean - 1.0
    residual_factor_second = ratio_second_moment - 2 * ratio_mean + 1.0
    variance = max(
        0.0,
        mean_squared_projection * residual_factor_second
        - (mean_projection * residual_factor_mean) ** 2,
    )
    return math.sqrt(variance)


def _weekly_player_projection(player, week):
    stats = getattr(player, "stats", {}) or {}
    weekly = stats.get(week, stats.get(str(week), {})) if isinstance(stats, dict) else {}
    weekly = weekly if isinstance(weekly, dict) else {}
    projected = weekly.get("projected_points", weekly.get("projectedPoints"))
    if projected is None:
        projected = getattr(player, "projected_points", None)
    projected = _safe_float(projected) if projected is not None else None
    return projected if projected is not None and projected > 0 else None


def _matchup_lineup_slot_order(settings):
    """Display configured starter slots in ESPN's familiar lineup grouping."""
    aliases = {"RB/WR/TE": "FLEX", "DST": "D/ST", "DEF": "D/ST"}
    configured = []
    for slot, count in (getattr(settings, "position_slot_counts", {}) or {}).items():
        try:
            count = int(count)
        except (TypeError, ValueError):
            continue
        slot = aliases.get(str(slot).upper(), str(slot).upper())
        if count > 0 and slot not in ("", "BE", "IR") and slot not in configured:
            configured.append(slot)
    preferred = ["QB", "TQB", "RB", "RB/WR", "WR", "WR/TE", "TE", "FLEX", "OP",
                 "DT", "DE", "DL", "LB", "CB", "S", "DB", "DP", "K", "P", "HC", "D/ST"]
    return ([slot for slot in preferred if slot in configured]
            + [slot for slot in configured if slot not in preferred]) if configured else preferred


def _live_lineup_projection(team_name, lineup, week):
    players = []
    variance = 0.0
    models = []
    for player in lineup or []:
        slot = str(getattr(player, "slot_position", "") or "")
        if slot in ("BE", "IR", ""):
            continue
        projected = _weekly_player_projection(player, week)
        progress = player_progress(player)
        scored = _safe_float(getattr(player, "points", 0))
        remaining = max(0.0, (projected or 0) - scored) if progress < 100 else 0
        if remaining == 0 and 0 < progress < 100:
            remaining = max(projected or 0, scored, 0) * (1-progress/100)
        if projected is not None and progress < 100:
            player_sd = max(3.0, 1.7 * math.sqrt(max(projected, 0.0)))
            model = player_score_model(player, week, mean=remaining, sd=player_sd * math.sqrt(max(0, 1-progress/100)), history_scale=max(0,1-progress/100))
            variance += model["variance"]
            models.append(model)
        player_id = int(getattr(player, "playerId", getattr(player, "player_id", 0)) or 0)
        nfl_team = str(getattr(player, "proTeam", "") or "").lower()
        photo_url = (f"https://a.espncdn.com/i/headshots/nfl/players/full/{player_id}.png"
                     if player_id > 0 else
                     f"https://a.espncdn.com/i/teamlogos/nfl/500/{nfl_team}.png" if nfl_team else "")
        players.append({
            "id": player_id,
            "photo_url": photo_url,
            "name": str(getattr(player, "name", "Unknown player")),
            "position": str(getattr(player, "position", "—")),
            "slot": slot,
            "actual_points": round(scored, 2),
            "projected_points": round(projected, 2) if projected is not None else None,
        })
    projection_count = sum(row["projected_points"] is not None for row in players)
    actual_total = sum(row["actual_points"] for row in players)
    draws = [actual_total + value for value in sample_team_scores(models, random.Random(f"{week}:{team_name}"), 10000)] if models else [actual_total]*10000
    return {
        "team": team_name,
        "actual_total": actual_total,
        "live_total": actual_total + sum(model["mean"] for model in models),
        "players": players,
        "starter_count": len(players),
        "projection_count": projection_count,
        "projected_total": round(sum(row["projected_points"] or 0 for row in players), 2),
        "projected_sd": round(math.sqrt(variance), 2),
        "score_density": score_density(draws),
        "score_interval95": central_score_interval(draws),
    }


def _source_bucket(value):
    label = str(value or "").strip().upper().replace("-", "_").replace(" ", "_")
    return SOURCE_MAP.get(label, "Unknown")


def _week_acquisition_sources(league, week):
    """Read historical roster acquisition labels directly from ESPN."""
    by_team_and_player = {}
    by_player = {}
    data = league.espn_request.league_get(params={"view": "mRoster", "scoringPeriodId": week})
    for team in data.get("teams", []) if isinstance(data, dict) else []:
        team_id = str(team.get("id", ""))
        roster = team.get("roster") or {}
        entries = roster.get("entries", []) if isinstance(roster, dict) else roster
        for entry in entries or []:
            if not isinstance(entry, dict):
                continue
            pool = entry.get("playerPoolEntry") or {}
            player = pool.get("player") or {}
            player_id = entry.get("playerId") or pool.get("id") or player.get("id")
            if player_id is None:
                continue
            source = _source_bucket(entry.get("acquisitionType") or pool.get("acquisitionType") or player.get("acquisitionType"))
            if source != "Unknown":
                player_id = int(player_id)
                by_team_and_player[(team_id, player_id)] = source
                by_player[player_id] = source
    return by_team_and_player, by_player


def _draft_acquisition_sources(league):
    """Map draft picks to their original fantasy teams when ESPN provides them."""
    result = {}
    try:
        data = league.espn_request.league_get(params={"view": "mDraftDetail"})
    except Exception as exc:
        print(f"Could not load draft picks for acquisition fallback: {exc}")
        return result
    detail = data.get("draftDetail") or {}
    picks = detail.get("picks") or detail.get("draftPicks") or []
    for pick in picks:
        if not isinstance(pick, dict):
            continue
        team_id = pick.get("teamId") or pick.get("team_id")
        player_id = pick.get("playerId") or pick.get("player_id")
        if player_id is None:
            player = pick.get("player") or {}
            player_id = player.get("id") if isinstance(player, dict) else None
        if team_id is not None and player_id is not None:
            result[(str(team_id), int(player_id))] = "Drafted"
    return result


def _weekly_transaction_acquisitions(league, max_week):
    """Reconstruct week-by-week acquisition types from ESPN's event history.

    Historical mRoster and BoxPlayer records often omit acquisitionType.
    Draft picks provide the initial ownership, executed waiver/free-agent
    transactions provide adds and drops, and the authenticated activity feed
    supplies accepted trade legs that mTransactions2 omits.
    """
    ownership = _draft_acquisition_sources(league)
    draft_ownership = dict(ownership)
    by_week = {}
    changes_by_week = defaultdict(list)
    date_weeks = defaultdict(list)
    roster_snapshots = {}
    for week in range(1, max_week + 1):
        try:
            roster_data = league.espn_request.league_get(params={"view": "mRoster", "scoringPeriodId": week})
            if isinstance(roster_data, dict) and isinstance(roster_data.get("teams"), list):
                observed = {}
                for team in roster_data.get("teams", []):
                    team_id = str(team.get("id", ""))
                    roster = team.get("roster") or {}
                    entries = roster.get("entries", []) if isinstance(roster, dict) else roster
                    for entry in entries or []:
                        if not isinstance(entry, dict):
                            continue
                        pool = entry.get("playerPoolEntry") or {}
                        player = pool.get("player") or {}
                        player_id = entry.get("playerId") or pool.get("id") or player.get("id")
                        if player_id is None or not team_id:
                            continue
                        source = _source_bucket(
                            entry.get("acquisitionType") or pool.get("acquisitionType")
                            or player.get("acquisitionType")
                        )
                        observed[(team_id, int(player_id))] = source
                roster_snapshots[week] = observed
        except Exception as exc:
            print(f"Could not reconcile roster history for acquisition week {week}: {exc}")
        try:
            data = league.espn_request.league_get(
                params={"view": "mTransactions2", "scoringPeriodId": week},
                headers={"x-fantasy-filter": json.dumps({"transactions": {
                    "filterType": {"value": ["TRADE_ACCEPT", "WAIVER", "FREEAGENT"]}
                }})},
            )
        except Exception as exc:
            print(f"Could not load acquisition transactions for week {week}: {exc}")
            continue
        for transaction in data.get("transactions", []) if isinstance(data, dict) else []:
            if not isinstance(transaction, dict):
                continue
            tx_type = str(transaction.get("type", "")).upper()
            status = str(transaction.get("status", "")).upper()
            try:
                date = int(transaction.get("processDate") or transaction.get("acceptedDate")
                           or transaction.get("proposedDate") or transaction.get("date") or 0)
            except (TypeError, ValueError):
                date = 0
            if tx_type == "TRADE_ACCEPT" and date:
                # Keep dates even when ESPN strips the accepted trade's player
                # items; recent_activity uses these to assign the trade week.
                date_weeks[week].append(date)
            if status not in {"EXECUTED", "PROCESSED"}:
                continue
            if tx_type not in {"TRADE_ACCEPT", "WAIVER", "FREEAGENT"}:
                continue
            for item in transaction.get("items", []) or []:
                if not isinstance(item, dict):
                    continue
                player_id = item.get("playerId") or item.get("player_id")
                if player_id is None:
                    continue
                try:
                    player_id = int(player_id)
                    from_id = str(item.get("fromTeamId") or item.get("from_team_id") or "")
                    to_id = str(item.get("toTeamId") or item.get("to_team_id")
                                 or transaction.get("teamId") or transaction.get("team_id") or "")
                except (TypeError, ValueError):
                    continue
                item_type = str(item.get("type", "")).upper()
                if tx_type == "TRADE_ACCEPT" and item_type == "TRADE" and from_id and to_id:
                    changes_by_week[week].append((date, "trade", [
                        {"id": player_id, "from": from_id, "to": to_id}
                    ]))
                elif tx_type in {"WAIVER", "FREEAGENT"}:
                    if item_type in {"DROP", "DROPPED"} and from_id and from_id != "0":
                        changes_by_week[week].append((date, "drop", player_id, from_id))
                    elif item_type in {"ADD", "ADDED"} and to_id and to_id != "0":
                        changes_by_week[week].append((date, "add", player_id, to_id))

    # TRADE_ACCEPT is present in public ESPN transaction responses, but its
    # items are commonly blank. The authenticated ACTIVITY_TRANSACTIONS feed
    # contains the paired team/player actions for accepted deals.
    try:
        activity_trades, _ = _activity_trade_rows(league, date_weeks)
    except Exception as exc:
        print(f"Could not load accepted trade movements for acquisition history: {exc}")
        activity_trades = []
    for trade in activity_trades:
        changes_by_week[int(trade["week"])].append(
            (int(trade.get("date_ms") or 0), "trade", trade["legs"])
        )

    for week in range(1, max_week + 1):
        for change in sorted(changes_by_week.get(week, []), key=lambda row: row[0]):
            date, action = change[0], change[1]
            if action == "drop":
                _, _, player_id, from_id = change
                ownership.pop((from_id, player_id), None)
            elif action == "add":
                _, _, player_id, to_id = change
                ownership[(to_id, player_id)] = "Waivers"
            elif action == "trade":
                for leg in change[2]:
                    player_id = int(leg["id"])
                    from_id, to_id = str(leg["from"]), str(leg["to"])
                    if from_id and from_id != "0":
                        ownership.pop((from_id, player_id), None)
                    if to_id and to_id != "0":
                        ownership[(to_id, player_id)] = "Traded"
        # Reconcile the event replay with ESPN's actual roster snapshot. It
        # catches add/drop movements that the transaction endpoint omits and
        # prevents stale ownership from leaking into later scoring weeks.
        if week in roster_snapshots:
            observed = roster_snapshots[week]
            reconciled = {}
            for key, explicit_source in observed.items():
                source = explicit_source if explicit_source != "Unknown" else ownership.get(key, "Unknown")
                if source == "Unknown":
                    source = draft_ownership.get(key, "Waivers")
                reconciled[key] = source
            ownership = reconciled
        by_week[week] = dict(ownership)
    return by_week


def _round_robin_rounds(team_count, rng):
    order = list(range(team_count))
    rng.shuffle(order)
    if team_count % 2:
        order.append(None)
    rounds = []
    for _ in range(len(order) - 1):
        rounds.append([(order[i], order[-1 - i]) for i in range(len(order) // 2)
                       if order[i] is not None and order[-1 - i] is not None])
        order = [order[0], order[-1], *order[1:-1]]
    return rounds


def _multiverse_rank(metrics, h2h_points, h2h_games, division_ids, tie_rule, rng):
    if tie_rule == "TOTAL_POINTS_SCORED":
        hierarchy = ("win_pct", "points_for", "head_to_head", "division_pct", "points_against", "coin")
    elif tie_rule == "INTRA_DIVISION_RECORD":
        hierarchy = ("division_pct", "head_to_head", "win_pct", "points_for", "points_against", "coin")
    else:
        hierarchy = ("win_pct", "head_to_head", "points_for", "division_pct", "points_against", "coin")

    def sort_group(indices, level=0):
        if len(indices) < 2 or level >= len(hierarchy):
            return indices
        criterion = hierarchy[level]
        if criterion == "head_to_head":
            played = [h2h_games[a][b] for a in indices for b in indices if a != b]
            valid = len(set(played)) <= 1
            values = {i: sum(h2h_points[i][j] for j in indices if j != i) if valid else 0.0 for i in indices}
        elif criterion == "coin":
            values = {i: rng.random() for i in indices}
        else:
            values = {i: metrics[i].get(criterion, 0.0) for i in indices}
        buckets = defaultdict(list)
        for i in indices:
            buckets[values[i]].append(i)
        result = []
        for value in sorted(buckets, reverse=True):
            result.extend(sort_group(buckets[value], level + 1))
        return result

    winners = []
    for division in division_ids:
        members = [i for i, row in enumerate(metrics) if row["division_id"] == division]
        if members:
            winners.append(sort_group(members)[0])
    selected = set(winners)
    winners.extend(sort_group([i for i in range(len(metrics)) if i not in selected]))
    return winners if winners else sort_group(list(range(len(metrics))))


def _simulate_multiverse(league, labels, teams, score_rows, completed_week,
                         regular_season_count, playoff_team_count, postseason_rows, actual_wins):
    """Sample valid round-robin schedules and aggregate standings and playoff outcomes."""
    team_count = len(labels)
    rng = random.Random((LEAGUE_ID * 1000003) ^ (YEAR * 9176) ^ completed_week)
    score_by_week = defaultdict(dict)
    for row in score_rows:
        if row["week"] <= completed_week:
            score_by_week[int(row["week"])][row["team"]] = float(row["score"])
    postseason_by_week = defaultdict(dict)
    for row in postseason_rows:
        postseason_by_week[int(row["week"])][row["team"]] = float(row["score"])
    complete_weeks = [week for week in range(1, completed_week + 1)
                      if all(team in score_by_week[week] for team in labels)]
    if team_count < 2:
        return {"simulations": 0, "weeks_used": [], "actual_wins": actual_wins,
                "distributions": {}, "first_place_counts": {},
                "playoff": {"semifinals_complete": False, "finals_complete": False,
                            "semifinal_matchups": {}, "final_matchups": {}, "champions": {}}}
    division_by_name = {str(team.team_name): str(getattr(team, "division_id", None)) for team in teams}
    division_ids = [str(key) for key in getattr(league.settings, "division_map", {}).keys()]
    tie_rule = str(getattr(league.settings, "playoff_seed_tie_rule", "H2H_RECORD") or "H2H_RECORD")
    distributions = {name: Counter() for name in labels}
    first_counts, semi_counts, final_counts, champion_counts = Counter(), Counter(), Counter(), Counter()
    samples = 0
    rounds_count = math.ceil(math.log2(playoff_team_count)) if playoff_team_count > 1 else 0
    period_length = max(1, int(getattr(league.settings, "playoff_matchup_period_length", 1) or 1))
    playoff_start = regular_season_count + 1
    complete_postseason_weeks = {week for week, scores in postseason_by_week.items()
                                 if all(team in scores for team in labels)}

    for _ in range(MULTIVERSE_SIMULATIONS):
        # Every draw needs a fresh random opponent schedule. Reusing one
        # round-robin across all iterations collapses the win distributions.
        base_rounds = _round_robin_rounds(team_count, rng)
        repeats = max(0, regular_season_count - len(base_rounds))
        schedule = base_rounds + [base_rounds[i % len(base_rounds)] for i in range(repeats)]
        wins, ties, games = [0] * team_count, [0] * team_count, [0] * team_count
        points_against = [0.0] * team_count
        div_wins, div_games = [0.0] * team_count, [0] * team_count
        h2h_points = [[0.0] * team_count for _ in labels]
        h2h_games = [[0] * team_count for _ in labels]
        for week in complete_weeks:
            if week > len(schedule):
                continue
            for left, right in schedule[week - 1]:
                left_score, right_score = score_by_week[week][labels[left]], score_by_week[week][labels[right]]
                games[left] += 1; games[right] += 1
                points_against[left] += right_score; points_against[right] += left_score
                if left_score > right_score:
                    wins[left] += 1; h2h_points[left][right] += 1
                elif right_score > left_score:
                    wins[right] += 1; h2h_points[right][left] += 1
                else:
                    ties[left] += 1; ties[right] += 1
                    h2h_points[left][right] += .5; h2h_points[right][left] += .5
                h2h_games[left][right] += 1; h2h_games[right][left] += 1
                if division_by_name[labels[left]] == division_by_name[labels[right]]:
                    div_games[left] += 1; div_games[right] += 1
                    div_wins[left] += 1 if left_score > right_score else (.5 if left_score == right_score else 0)
                    div_wins[right] += 1 if right_score > left_score else (.5 if right_score == left_score else 0)
        metrics = []
        for i, name in enumerate(labels):
            points_for = sum(score_by_week[w][name] for w in complete_weeks)
            metrics.append({"win_pct": (wins[i] + .5 * ties[i]) / games[i] if games[i] else 0,
                            "points_for": points_for, "points_against": points_against[i],
                            "division_pct": div_wins[i] / div_games[i] if div_games[i] else 0,
                            "division_id": division_by_name[name]})
            distributions[name][wins[i]] += 1
        samples += 1
        ranking = _multiverse_rank(metrics, h2h_points, h2h_games, division_ids, tie_rule, rng)
        first_counts[labels[ranking[0]]] += 1

        if rounds_count < 1:
            continue
        seed_order = [1, 2]
        for round_size in (2 ** power for power in range(2, rounds_count + 1)):
            seed_order = [seed for current in seed_order for seed in (current, round_size + 1 - current)]
        nodes = [ranking[seed - 1] if seed <= playoff_team_count else None for seed in seed_order]
        semifinal_round = max(0, rounds_count - 2)
        round_index = 0
        while len(nodes) > 1:
            games_this_round = [(nodes[i], nodes[i + 1]) for i in range(0, len(nodes), 2)]
            period_weeks = list(range(playoff_start + round_index * period_length,
                                      playoff_start + (round_index + 1) * period_length))
            if not all(week in complete_postseason_weeks for week in period_weeks):
                break
            if round_index == semifinal_round:
                for left, right in games_this_round:
                    if left is not None and right is not None:
                        semi_counts[" vs ".join(sorted((labels[left], labels[right])))] += 1
            winners = []
            for left, right in games_this_round:
                if left is None or right is None:
                    winners.append(left if right is None else right)
                    continue
                left_points = sum(postseason_by_week[week][labels[left]] for week in period_weeks)
                right_points = sum(postseason_by_week[week][labels[right]] for week in period_weeks)
                if left_points == right_points:
                    winner = left if ranking.index(left) < ranking.index(right) else right
                else:
                    winner = left if left_points > right_points else right
                winners.append(winner)
            if round_index == semifinal_round and len(winners) >= 2:
                final_counts[" vs ".join(sorted((labels[winners[0]], labels[winners[1]])))] += 1
            if round_index == rounds_count - 1 and winners:
                champion_counts[labels[winners[0]]] += 1
            nodes = winners
            round_index += 1

    dist = {name: [{"wins": wins, "count": count, "probability": count / max(samples, 1)}
                   for wins, count in sorted(distributions[name].items())] for name in labels}
    champion_mode = bool(champion_counts)
    return {"simulations": samples, "weeks_used": complete_weeks, "actual_wins": actual_wins,
            "distributions": dist, "first_place_counts": dict(champion_counts if champion_mode else first_counts),
            "first_place_label": "Potential playoff titles" if champion_mode else "First-place finishes",
            "playoff": {"semifinals_complete": bool(semi_counts), "finals_complete": bool(champion_counts),
                        "semifinal_matchups": dict(semi_counts), "final_matchups": dict(final_counts),
                        "champions": dict(champion_counts)}}


def _trade_rating(points_per_week):
    """Assign a consistent five-level rating from net points per week."""
    if points_per_week is None:
        return "Awaiting points"
    if points_per_week >= 5:
        return "GM of the Year"
    if points_per_week >= 1:
        return "Won the Trade"
    if points_per_week > -1:
        return "Even Trade"
    if points_per_week > -5:
        return "Lost the Trade"
    return "Fleeced"


def _bucket(position, slot):
    if slot in ("BE", "IR"):
        return None
    return POSITIONS.get(position)


def _slot_positions(slot):
    label = str(slot or "").upper().replace("D/ST", "DEF").strip()
    aliases = {
        "FLEX": {"RB", "WR", "TE"},
        "RB/WR": {"RB", "WR"}, "WR/RB": {"RB", "WR"},
        "WR/TE": {"WR", "TE"}, "TE/WR": {"WR", "TE"},
        "RB/WR/TE": {"RB", "WR", "TE"}, "WR/RB/TE": {"RB", "WR", "TE"},
        "OP": {"QB", "RB", "WR", "TE"},
        "SUPERFLEX": {"QB", "RB", "WR", "TE"},
    }
    if label in aliases:
        return aliases[label]
    if "/" in label:
        return {POSITIONS.get(part.strip(), part.strip()) for part in label.split("/")}
    return {POSITIONS.get(label, label)} if label else set()


def _eligible_for_lineup_slot(player, slot):
    position = POSITIONS.get(str(getattr(player, "position", "")).upper(), str(getattr(player, "position", "")).upper())
    eligible = getattr(player, "eligibleSlots", []) or []
    eligible_positions = {position}
    for eligible_slot in eligible:
        eligible_positions.update(_slot_positions(eligible_slot))
    return bool(eligible_positions & _slot_positions(slot))


def _optimal_lineup_points(lineup):
    """Maximize weekly points while filling the same starter-slot mix ESPN used."""
    players = [player for player in (lineup or []) if getattr(player, "slot_position", "") != "IR"]
    slots = [str(getattr(player, "slot_position", "") or "")
             for player in players if getattr(player, "slot_position", "") not in ("BE", "IR", "")]
    if not slots:
        return sum(_safe_float(getattr(player, "points", 0)) for player in players)

    # Dynamic programming across roster players and the league's actual starter slots.
    # A bitmask prevents the same player from filling two positions.
    states = {0: 0.0}
    for slot in slots:
        next_states = {}
        for used, total in states.items():
            for index, player in enumerate(players):
                bit = 1 << index
                if used & bit or not _eligible_for_lineup_slot(player, slot):
                    continue
                mask = used | bit
                score = total + _safe_float(getattr(player, "points", 0))
                if score > next_states.get(mask, float("-inf")):
                    next_states[mask] = score
        if not next_states:
            return sum(_safe_float(getattr(player, "points", 0))
                       for player in players if getattr(player, "slot_position", "") not in ("BE", "IR"))
        states = next_states
    return max(states.values(), default=0.0)


def _team_ids(box):
    return (
        getattr(getattr(box, "home_team", None), "team_id", None),
        getattr(getattr(box, "away_team", None), "team_id", None),
    )


def _raw_trade_transactions(league, week):
    """Fetch trade rows without espn-api's strict required-status conversion.

    Some ESPN mTransactions2 rows omit ``status``. The espn-api Transaction
    constructor indexes that field directly, which can otherwise discard an
    entire scoring period. Normalize only accepted trade rows with a usable
    completion date, then let espn-api fill missing player legs where supported.
    """
    params = {"view": "mTransactions2", "scoringPeriodId": week}
    filters = {"transactions": {"filterType": {"value": ["TRADE_ACCEPT"]}}}
    data = league.espn_request.league_get(
        params=params,
        headers={"x-fantasy-filter": json.dumps(filters)},
    )
    rows = data.get("transactions") or []
    module = importlib.import_module(type(league).__module__)
    transaction_class = getattr(module, "Transaction")
    player_class = getattr(module, "Player")
    transactions = []
    malformed_rows = 0
    trade_dates = []
    found_trade = False

    for raw in rows:
        if not isinstance(raw, dict) or str(raw.get("type", "")).upper() != "TRADE_ACCEPT":
            continue
        found_trade = True
        raw_date = raw.get("processDate") or raw.get("acceptedDate") or raw.get("proposedDate")
        if raw_date:
            try:
                trade_dates.append(int(raw_date))
            except (TypeError, ValueError):
                pass
        normalized = dict(raw)
        # Missing status is not proof that a proposed trade was completed.
        # Keep its timestamp for matching, but do not turn it into a trade.
        if str(normalized.get("status", "")).upper() != "EXECUTED":
            malformed_rows += 1
            continue
        try:
            transactions.append(transaction_class(
                normalized, league.player_map, league.get_team_data
            ))
        except (KeyError, TypeError, ValueError):
            malformed_rows += 1

    # ESPN sometimes omits trade items except for one participant. Use the
    # library's item-filling helper when this installed version provides it.
    fill_items = getattr(league, "_fill_trade_accept_from_player_cards", None)
    if transactions and callable(fill_items):
        fill_items(transactions, week, {"TRADE_ACCEPT"}, True, None, "week", player_class)
    return transactions, malformed_rows, trade_dates, found_trade


def _activity_trade_rows(league, date_weeks):
    """Rebuild team-to-team movements from ESPN's league activity feed.

    mTransactions2 can omit the player legs for deals between other managers.
    The league activity feed emits matching TRADE_SENT and TRADE_RECEIVED
    events, so pair those by player and team to recover the full trade.
    """
    activities = []
    offset = 0
    page_size = 25
    seen_pages = set()
    for _ in range(40):  # cap backfill at 1,000 activity topics
        page = league.recent_activity(size=page_size, msg_type="TRADED", offset=offset) or []
        if not page:
            break
        signature = tuple((int(getattr(a, "date", 0) or 0), repr(a)) for a in page)
        if signature in seen_pages:
            break
        seen_pages.add(signature)
        activities.extend(page)
        if len(page) < page_size:
            break
        offset += page_size

    # Map feed timestamps to the scoring period reported by the transaction
    # endpoint. Those rows can provide dates even when their status/items are
    # malformed.
    dated_weeks = [(stamp, week) for week, stamps in date_weeks.items() for stamp in stamps]
    trades = {}
    unmatched_dates = 0
    for activity in activities:
        stamp = int(getattr(activity, "date", 0) or 0)
        if not stamp:
            continue
        actions = getattr(activity, "actions", []) or []
        sent, received = [], []
        for action in actions:
            if len(action) < 3:
                continue
            team, kind, player = action[:3]
            tid = getattr(team, "team_id", None)
            pid = getattr(player, "playerId", player if isinstance(player, (int, str)) else None)
            if tid is None or pid is None:
                continue
            try:
                entry = (int(pid), str(tid))
            except (TypeError, ValueError):
                continue
            if kind == "TRADE_SENT":
                sent.append(entry)
            elif kind == "TRADE_RECEIVED":
                received.append(entry)

        legs = []
        for player_id, from_id in sent:
            destinations = [to_id for received_id, to_id in received if received_id == player_id and to_id != from_id]
            for to_id in destinations[:1]:
                legs.append({"id": player_id, "from": from_id, "to": to_id})
        if not legs:
            continue

        participants = sorted({leg[side] for leg in legs for side in ("from", "to")})
        if len(participants) < 2:
            continue
        if dated_weeks:
            nearest_stamp, week = min(dated_weeks, key=lambda pair: abs(pair[0] - stamp))
            if abs(nearest_stamp - stamp) > 48 * 60 * 60 * 1000:
                unmatched_dates += 1
                continue
        else:
            unmatched_dates += 1
            continue
        leg_signature = ",".join(
            f"{leg['id']}:{leg['from']}>{leg['to']}"
            for leg in sorted(legs, key=lambda item: (item["id"], item["from"], item["to"]))
        )
        trade_key = f"activity:{stamp}:{','.join(participants)}:{leg_signature}"
        trades[trade_key] = {
            "id": trade_key,
            "week": int(week),
            "date_ms": stamp,
            "legs": legs,
            "participants": participants,
        }
    return list(trades.values()), unmatched_dates


def _player_bye_week(player):
    explicit = getattr(player, "bye_week", None) or getattr(player, "byeWeek", None)
    try:
        if explicit:
            return int(explicit)
    except (TypeError, ValueError):
        pass
    schedule = getattr(player, "schedule", None) or {}
    if isinstance(schedule, dict):
        played_weeks = set()
        for key, game in schedule.items():
            try:
                week = int(key)
            except (TypeError, ValueError):
                continue
            if game:
                played_weeks.add(week)
    elif isinstance(schedule, (list, tuple)):
        played_weeks = {index + 1 for index, game in enumerate(schedule) if game}
    else:
        played_weeks = set()
    return next((week for week in range(1, 19) if week not in played_weeks), None) if played_weeks else None


def _current_rosters(league, completed_week, max_week, acquisition_history,
                     player_weekly_history, player_scoring_history):
    slot_names = {
        "0": "QB", "2": "RB", "4": "WR", "6": "TE", "16": "D/ST",
        "17": "K", "20": "BE", "21": "IR", "23": "FLEX", "24": "OP",
        "25": "DE", "26": "DT", "27": "LB", "28": "CB", "29": "S",
        "30": "DB", "31": "DP", "32": "DL",
    }
    slot_order = {name: index for index, name in enumerate((
        "QB", "RB", "WR", "TE", "FLEX", "OP", "K", "D/ST", "BE", "IR",
        "DE", "DT", "LB", "CB", "S", "DB", "DP", "DL",
    ))}

    def slot_label(player):
        raw = getattr(player, "lineupSlot", None)
        if raw is None or str(raw).strip() == "":
            raw = getattr(player, "slot_position", None)
        if raw is None or str(raw).strip() == "":
            raw = "BE"
        label = str(raw).strip().upper()
        return slot_names.get(label, label)

    result = {}
    position_ratio_rows = defaultdict(list)
    player_card_stats = {}
    player_ids_needing_history = set()
    player_bye_weeks = {}
    player_existing_score_counts = {}
    for roster_team in league.teams:
        for player in getattr(roster_team, "roster", []) or []:
            player_id = int(getattr(player, "playerId", 0) or 0)
            if player_id == 0:
                continue
            bye_week = _player_bye_week(player)
            player_bye_weeks[player_id] = bye_week
            score_weeks, projection_weeks = set(), set()

            def count_week(week, actual, projected=None):
                try:
                    week = int(week)
                except (TypeError, ValueError):
                    return
                if not 1 <= week <= int(completed_week) or week == bye_week:
                    return
                if actual is not None:
                    score_weeks.add(week)
                if projected is not None and _safe_float(projected) > 0:
                    projection_weeks.add(week)

            for week, row in player_scoring_history.get(player_id, {}).items():
                count_week(week, row.get("actual"), row.get("projected"))
            for (_, history_player_id), history_rows in player_weekly_history.items():
                if history_player_id == player_id:
                    for row in history_rows:
                        count_week(row.get("week"), row.get("points"))
            player_stats = getattr(player, "stats", {}) or {}
            if isinstance(player_stats, dict):
                for week, row in player_stats.items():
                    if isinstance(row, dict):
                        count_week(week, row.get("points"), row.get("projected_points", row.get("projectedPoints")))
            # Full player cards provide participation evidence for zero-score weeks.
            player_ids_needing_history.add(player_id)
            player_existing_score_counts[player_id] = len(score_weeks)
    if player_ids_needing_history:
        player_ids = sorted(player_ids_needing_history)

        def collect_player_cards(player_ids, label):
            try:
                cards = league.player_info(playerId=player_ids)
                if cards and not isinstance(cards, (list, tuple)):
                    cards = [cards]
                for card in cards or []:
                    try:
                        card_id = int(getattr(card, "playerId", 0) or 0)
                    except (TypeError, ValueError):
                        continue
                    stats = getattr(card, "stats", {}) or {}
                    if card_id != 0 and isinstance(stats, dict):
                        player_card_stats[card_id] = stats
            except Exception as exc:
                print(f"Could not load {label} player-card stats for roster SD calculations: {exc}")

        # Smaller batches avoid incomplete ESPN card responses for large leagues.
        for offset in range(0, len(player_ids), 25):
            collect_player_cards(player_ids[offset:offset + 25], "batched season")

        def card_week_count(stats, player_id, field):
            count = 0
            for week in range(1, int(completed_week) + 1):
                if week == player_bye_weeks.get(player_id):
                    continue
                row = stats.get(week, stats.get(str(week), {})) if isinstance(stats, dict) else {}
                if isinstance(row, dict) and row.get(field) is not None:
                    count += 1
            return count

        # If a batch omitted a card or its weekly breakdown, retry just that player.
        for player_id in player_ids:
            card_stats = player_card_stats.get(player_id, {})
            actual_weeks = max(player_existing_score_counts.get(player_id, 0), card_week_count(card_stats, player_id, "points"))
            if player_id not in player_card_stats or actual_weeks < 2:
                collect_player_cards([player_id], f"individual player {player_id}")

    for team in league.teams:
        players = []
        team_id = str(team.team_id)
        for player in getattr(team, "roster", []) or []:
            player_id = int(getattr(player, "playerId", 0) or 0)
            all_week_rows = dict(player_scoring_history.get(player_id, {}))
            bye_week = _player_bye_week(player)
            # The season box scores cover every fantasy team that rostered the
            # player. Use them to fill any gaps in ESPN's current roster stats.
            for (_, historical_player_id), history_rows in player_weekly_history.items():
                if historical_player_id != player_id:
                    continue
                for history_row in history_rows:
                    week = int(history_row.get("week", 0) or 0)
                    if not week or week > completed_week or week == bye_week:
                        continue
                    all_week_rows.setdefault(week, {
                        "actual": _safe_float(history_row.get("points")),
                        "projected": None,
                        "played": True,
                    })
            player_stats_sources = (
                player_card_stats.get(player_id, {}),
                getattr(player, "stats", {}) or {},
            )
            for player_stats in player_stats_sources:
                if not isinstance(player_stats, dict):
                    continue
                for week in range(1, int(completed_week) + 1):
                    weekly = player_stats.get(week, player_stats.get(str(week), {}))
                    if not isinstance(weekly, dict):
                        continue
                    actual = weekly.get("points")
                    if actual is None:
                        continue
                    projected = weekly.get("projected_points", weekly.get("projectedPoints"))
                    # Prefer historical box-score actuals; use player cards to
                    # fill unowned weeks and missing projections.
                    projected_value = _safe_float(projected) if projected is not None and _safe_float(projected) > 0 else None
                    existing = all_week_rows.get(week)
                    if existing is None:
                        all_week_rows[week] = {
                            "actual": _safe_float(actual),
                            "projected": projected_value,
                            "played": week != bye_week,
                        }
                    else:
                        if existing.get("actual") is None:
                            existing["actual"] = _safe_float(actual)
                        if existing.get("projected") is None and projected_value is not None:
                            existing["projected"] = projected_value
            # Keep zero scores only when ESPN records participation, not merely a scheduled game.
            for history_week, history_row in all_week_rows.items():
                evidence = [source.get(int(history_week), source.get(str(history_week), {})) for source in player_stats_sources if isinstance(source, dict)]
                history_row["played"] = int(history_week) != bye_week and participated_week(history_row.get("actual"), evidence)
            weekly_rows = sorted(((week,row) for week,row in all_week_rows.items() if row.get("played")), key=lambda item: int(item[0]))
            actual_scores = [
                _safe_float(row["actual"])
                for week, row in weekly_rows
                if row.get("actual") is not None and int(week) != bye_week
            ]
            projection_residuals = [
                _safe_float(row["actual"]) - _safe_float(row["projected"])
                for week, row in weekly_rows
                if row.get("actual") is not None
                and row.get("projected") is not None
                and int(week) != bye_week
            ]
            # Use the full league-wide weekly history for the current rostered
            # player, regardless of which fantasy team owned them that week.
            # Bye weeks are excluded when the weekly rows are collected.
            ppg = sum(actual_scores) / len(actual_scores) if actual_scores else 0.0
            points_vs_projection_ppg = (
                sum(projection_residuals) / len(projection_residuals) if projection_residuals else None
            )
            weekly_score_rows = [
                {
                    "week": int(week),
                    "score": round(_safe_float(row.get("actual")), 2),
                    "projected": round(_safe_float(row.get("projected")), 2)
                    if row.get("projected") is not None else None,
                }
                for week, row in weekly_rows
                if row.get("actual") is not None
                and 1 <= int(week) <= int(completed_week)
                and int(week) != bye_week
            ]
            current_projection_week = int(getattr(league, "current_week", completed_week + 1) or completed_week + 1)
            current_projection = None
            for stats_source in (getattr(player, "stats", {}) or {}, player_card_stats.get(player_id, {})):
                if not isinstance(stats_source, dict):
                    continue
                current_stats = stats_source.get(current_projection_week, stats_source.get(str(current_projection_week), {}))
                if not isinstance(current_stats, dict):
                    continue
                projected = current_stats.get("projected_points", current_stats.get("projectedPoints"))
                projected = _safe_float(projected) if projected is not None else None
                if projected is not None and projected > 0:
                    current_projection = round(projected, 2)
                    break
            if current_projection is None:
                latest_projection = next((
                    (row["projected"], row["week"])
                    for row in reversed(weekly_score_rows)
                    if row.get("projected") is not None and row["projected"] > 0
                ), None)
                if latest_projection:
                    current_projection, current_projection_week = latest_projection
                else:
                    current_projection = _safe_float(getattr(player, "projected_avg_points", None))
                    if current_projection is not None and current_projection <= 0:
                        current_projection = None
                    elif current_projection is not None:
                        current_projection = round(current_projection, 2)
                        current_projection_week = None

            def sample_variance(values):
                if len(values) < 2:
                    return None
                mean = sum(values) / len(values)
                return sum((value - mean) ** 2 for value in values) / (len(values) - 1)

            projection_model = _fit_projection_ratio_model(weekly_score_rows)
            if projection_model:
                projection_model["source"] = "player fit"
            projection_variance = (
                projection_model["projection_error_sd"] ** 2 if projection_model else None
            )
            raw_variance = sample_variance(actual_scores)
            team_player_history = player_weekly_history.get((team_id, player_id), [])
            started_points = sum(row["points"] for row in team_player_history if row["started"])
            nonstarter_points = sum(row["points"] for row in team_player_history if not row["started"])
            team_points = started_points + nonstarter_points
            realized_pct = 100.0 * started_points / team_points if team_points > 0 else None

            ownership_rows = [
                (week, acquisition_history.get(week, {}).get((team_id, player_id)))
                for week in range(1, max(0, int(max_week)) + 1)
                if (team_id, player_id) in acquisition_history.get(week, {})
            ]
            acquisition = ownership_rows[-1][1] if ownership_rows else _source_bucket(
                getattr(player, "acquisitionType", "")
            )
            if acquisition == "Unknown":
                acquisition = "Waivers"
            acquisition_week = None
            if ownership_rows and acquisition != "Drafted":
                latest_week = ownership_rows[-1][0]
                acquisition_week = latest_week
                for week in range(latest_week - 1, 0, -1):
                    previous_source = acquisition_history.get(week, {}).get((team_id, player_id))
                    if previous_source != acquisition:
                        break
                    acquisition_week = week
            pos_rank = getattr(player, "posRank", None) or getattr(player, "position_rank", None)
            try:
                pos_rank = int(pos_rank) if pos_rank is not None else None
            except (TypeError, ValueError):
                pos_rank = None
            nfl_team = getattr(player, "proTeam", None) or getattr(player, "pro_team", None) or "—"
            nfl_logo_slugs = {
                "ARI":"ari", "ATL":"atl", "BAL":"bal", "BUF":"buf", "CAR":"car", "CHI":"chi",
                "CIN":"cin", "CLE":"cle", "DAL":"dal", "DEN":"den", "DET":"det", "GB":"gb",
                "HOU":"hou", "IND":"ind", "JAX":"jax", "JAC":"jax", "KC":"kc", "LAC":"lac",
                "LAR":"lar", "LV":"lv", "MIA":"mia", "MIN":"min", "NE":"ne", "NO":"no",
                "NYG":"nyg", "NYJ":"nyj", "PHI":"phi", "PIT":"pit", "SEA":"sea", "SF":"sf",
                "TB":"tb", "TEN":"ten", "WAS":"wsh", "WSH":"wsh",
                "ARIZONA CARDINALS":"ari", "ATLANTA FALCONS":"atl", "BALTIMORE RAVENS":"bal",
                "BUFFALO BILLS":"buf", "CAROLINA PANTHERS":"car", "CHICAGO BEARS":"chi",
                "CINCINNATI BENGALS":"cin", "CLEVELAND BROWNS":"cle", "DALLAS COWBOYS":"dal",
                "DENVER BRONCOS":"den", "DETROIT LIONS":"det", "GREEN BAY PACKERS":"gb",
                "HOUSTON TEXANS":"hou", "INDIANAPOLIS COLTS":"ind", "JACKSONVILLE JAGUARS":"jax",
                "KANSAS CITY CHIEFS":"kc", "LAS VEGAS RAIDERS":"lv", "LOS ANGELES CHARGERS":"lac",
                "LOS ANGELES RAMS":"lar", "MIAMI DOLPHINS":"mia", "MINNESOTA VIKINGS":"min",
                "NEW ENGLAND PATRIOTS":"ne", "NEW ORLEANS SAINTS":"no", "NEW YORK GIANTS":"nyg",
                "NEW YORK JETS":"nyj", "PHILADELPHIA EAGLES":"phi", "PITTSBURGH STEELERS":"pit",
                "SAN FRANCISCO 49ERS":"sf", "SEATTLE SEAHAWKS":"sea", "TAMPA BAY BUCCANEERS":"tb",
                "TENNESSEE TITANS":"ten", "WASHINGTON COMMANDERS":"wsh",
            }
            nfl_team_key = str(nfl_team).strip().upper()
            nfl_slug = nfl_logo_slugs.get(nfl_team_key)
            if not nfl_slug and str(getattr(player, "position", "")).upper() in ("D/ST", "DST", "DEF"):
                player_name_key = str(getattr(player, "name", "")).upper()
                nfl_slug = next((slug for name, slug in nfl_logo_slugs.items() if len(name) > 3 and name in player_name_key), None)
            player_position = str(getattr(player, "position", "—"))
            position_ratio_rows[player_position].extend(weekly_score_rows)
            players.append({
                "id": player_id,
                "name": str(getattr(player, "name", "Unknown player")),
                "injury_status": str(getattr(player, "injuryStatus", "") or ""),
                "position": player_position,
                "slot": slot_label(player),
                "ppg": round(ppg, 2),
                "points_vs_projection_ppg": round(points_vs_projection_ppg, 2) if points_vs_projection_ppg is not None else None,
                "projection_sd": round(math.sqrt(projection_variance), 2) if projection_variance is not None else None,
                "raw_sd": round(math.sqrt(raw_variance), 2) if raw_variance is not None else None,
                "score_games": len(actual_scores),
                "projection_games": len(projection_residuals),
                "projection_model": projection_model,
                "weekly_scores": weekly_score_rows,
                "current_projection": current_projection,
                "current_projection_week": current_projection_week if current_projection is not None else None,
                "realized_pct": round(realized_pct, 1) if realized_pct is not None else None,
                "started_points": round(started_points, 2),
                "nonstarter_points": round(nonstarter_points, 2),
                "acquisition": acquisition,
                "acquisition_week": acquisition_week if acquisition != "Drafted" else None,
                "pos_rank": pos_rank,
                "bye_week": _player_bye_week(player),
                "nfl_team": str(nfl_team),
                "photo_url": f"https://a.espncdn.com/i/headshots/nfl/players/full/{player_id}.png" if player_id > 0 else "",
                "team_logo_url": f"https://a.espncdn.com/i/teamlogos/nfl/500/scoreboard/{nfl_slug}.png" if nfl_slug else "",
                "projected_remaining": round(max(
                    0.0,
                    _safe_float(getattr(player, "projected_total_points", 0))
                    - _safe_float(getattr(player, "total_points", 0)),
                ), 1),
            })
        # Keep every starter above the bench so the table can draw one clear
        # divider even when the league uses defensive individual player slots.
        players.sort(key=lambda item: (
            item["slot"] in ("BE", "IR"),
            slot_order.get(item["slot"], 100),
            item["name"].casefold(),
        ))
        result[str(team.team_id)] = players
    rostered_players = [player for players in result.values() for player in players]
    position_ratio_priors = {
        position: _fit_projection_ratio_model(rows)
        for position, rows in position_ratio_rows.items()
    }
    all_ratio_rows = [row for rows in position_ratio_rows.values() for row in rows]
    league_ratio_prior = _fit_projection_ratio_model(all_ratio_rows)
    for player in rostered_players:
        if player["projection_model"] is not None:
            continue
        player_rows = player["weekly_scores"]
        has_projection_pair = any(
            row.get("score") is not None and row.get("projected") is not None and row["projected"] > 0
            for row in player_rows
        )
        if not has_projection_pair:
            continue
        ratio_prior = position_ratio_priors.get(player["position"])
        prior_source = f"{player['position']} position prior"
        if ratio_prior is None:
            ratio_prior = league_ratio_prior
            prior_source = "league-wide prior"
        if not ratio_prior:
            continue
        projection_sd = _projection_error_sd(player_rows, ratio_prior)
        if projection_sd is None:
            continue
        player_model = dict(ratio_prior)
        player_model["source"] = prior_source
        player_model["projection_games"] = player["projection_games"]
        player_model["positive_games"] = sum(
            row["score"] > 0
            for row in player_rows
            if row.get("score") is not None and row.get("projected") is not None and row["projected"] > 0
        )
        player_model["projection_error_sd"] = projection_sd
        player["projection_model"] = player_model
        player["projection_sd"] = round(projection_sd, 2)
    missing_score_sd = sum(player["score_games"] < 2 for player in rostered_players)
    missing_projection_sd = sum(player["projection_sd"] is None for player in rostered_players)
    print(
        f"Roster SD coverage: {len(rostered_players)} players; "
        f"{missing_score_sd} have fewer than two completed scores; "
        f"{missing_projection_sd} have no individual or pooled projection-error estimate."
    )
    return result


NFL_WEEK_DATES = {
    14: ("2026-12-11", "2026-12-15"),
    15: ("2026-12-18", "2026-12-22"),
    16: ("2026-12-25", "2026-12-30"),
    17: ("2027-01-01", "2027-01-06"),
}


def _league_schedule_metadata(league, fallback_regular_weeks):
    """Read matchup periods and playoff rounds from ESPN's league settings."""
    try:
        data = league.espn_request.league_get(params={"view": "mSettings"})
        league_settings = data.get("settings") or {}
        settings = league_settings.get("scheduleSettings") or {}
    except Exception as exc:
        print(f"Could not read playoff period dates from ESPN settings: {exc}")
        league_settings = {}
        settings = {}

    matchup_periods = settings.get("matchupPeriods") or {}
    try:
        regular_period_count = int(settings.get("matchupPeriodCount") or fallback_regular_weeks)
    except (TypeError, ValueError):
        regular_period_count = fallback_regular_weeks
    regular_weeks = sorted({
        int(week)
        for period, weeks in matchup_periods.items()
        if str(period).isdigit() and int(period) <= regular_period_count
        for week in (weeks or [])
    })
    regular_count = max(regular_weeks, default=int(fallback_regular_weeks))

    def date_label(weeks):
        dates = [NFL_WEEK_DATES[week] for week in weeks if week in NFL_WEEK_DATES]
        if not dates:
            return "dates set by NFL schedule"
        first = datetime.strptime(dates[0][0], "%Y-%m-%d").date()
        last = datetime.strptime(dates[-1][1], "%Y-%m-%d").date()
        if first.year == last.year:
            return f"{first.strftime('%b')} {first.day}–{last.strftime('%b')} {last.day}, {last.year}"
        return f"{first.strftime('%b')} {first.day}, {first.year}–{last.strftime('%b')} {last.day}, {last.year}"

    playoff_rounds = []
    playoff_periods = sorted(
        ((int(period), [int(week) for week in weeks])
         for period, weeks in matchup_periods.items()
         if str(period).isdigit() and int(period) > regular_period_count),
        key=lambda item: item[0],
    )
    for index, (period, weeks) in enumerate(playoff_periods):
        weeks = sorted(weeks)
        if index == 0:
            label = "Semifinals" if len(playoff_periods) == 2 else "Playoff Round 1"
        elif index == len(playoff_periods) - 1:
            label = "Championship and placement" if len(playoff_periods) == 2 else "Championship and placement"
        else:
            label = f"Playoff Round {index + 1}"
        playoff_rounds.append({
            "period": period,
            "label": label,
            "nfl_weeks": weeks,
            "date_range": date_label(weeks),
        })
    try:
        playoff_team_count = max(0, int(settings.get("playoffTeamCount") or 0))
    except (TypeError, ValueError):
        playoff_team_count = 0
    divisions = settings.get("divisions") or []
    playoff_tier_type = (
        settings.get("playoffTierType")
        or league_settings.get("playoffTierType")
        or getattr(getattr(league, "settings", None), "playoff_tier_type", None)
        or ""
    )
    return {
        "regular_season_count": regular_count,
        "playoff_team_count": playoff_team_count,
        "playoff_rounds": playoff_rounds,
        "division_count": len(divisions),
        "playoff_seeding_rule": settings.get("playoffSeedingRule"),
        "playoff_tier_type": str(playoff_tier_type).strip().upper(),
        "divisions": divisions,
        "matchup_periods": matchup_periods,
        "lineup_slot_counts": (league_settings.get("rosterSettings") or {}).get("lineupSlotCounts", {}),
    }


def _trade_data(league, team_names, completed_week, player_weekly_history=None):
    """Read each week's raw transaction records and calculate realized value.

    ESPN has changed the shape and access rules for trade items over time. Rows
    without both sides' player movements are omitted rather than presented as
    complete deals. The page reports when credentials are needed or no complete
    trade records were returned.
    """
    player_weekly_history = player_weekly_history or {}
    raw_trades = {}
    incomplete_trade_rows = 0
    warning = ""
    malformed_weeks = []
    date_weeks = defaultdict(list)
    for week in range(1, max(league.current_week, 1) + 1):
        try:
            transactions, malformed_rows, trade_dates, found_trade = _raw_trade_transactions(league, week)
            date_weeks[week].extend(trade_dates)
            if malformed_rows:
                malformed_weeks.append(week)
                print(f"Skipped {malformed_rows} malformed ESPN trade row(s) for week {week}")
        except Exception as exc:  # keep the rest of the public dashboard available
            warning = "ESPN returned an error while reading transaction history. Verify the ESPN_S2 and SWID secrets and check the Actions build log for details."
            print(f"Trade history unavailable for week {week}: {exc}")
            continue
        for transaction in transactions or []:
            status = str(getattr(transaction, "status", "")).upper()
            if getattr(transaction, "type", "") != "TRADE_ACCEPT" or status != "EXECUTED":
                continue
            legs = []
            for item in getattr(transaction, "items", []) or []:
                if str(getattr(item, "type", "")).upper() != "TRADE":
                    continue
                player_id = getattr(item, "playerId", None)
                from_id = getattr(item, "from_team_id", None)
                to_id = getattr(item, "to_team_id", None)
                if player_id is None or from_id is None or to_id is None:
                    continue
                if int(from_id or 0) == 0 or int(to_id or 0) == 0:
                    continue
                legs.append({"id": int(player_id), "from": str(from_id), "to": str(to_id)})
            participants = sorted(
                {leg[side] for leg in legs for side in ("from", "to")},
                key=lambda tid: (team_names.get(tid, "").lower() != "league manager", team_names.get(tid, "").lower()),
            )
            if len(participants) < 2 or not legs:
                incomplete_trade_rows += 1
                continue
            trade_date = getattr(transaction, "date", None)
            trade_id = str(getattr(transaction, "id", None) or f"{week}:{trade_date}:{getattr(transaction, 'team_id', '')}")
            raw_trades[trade_id] = {
                "id": trade_id,
                "week": int(getattr(transaction, "scoring_period", None) or week),
                "date_ms": int(trade_date or 0),
                "legs": legs,
                "participants": participants,
            }

    # ESPN's transaction endpoint may only include item movements for the
    # authenticated manager's trades. Fill gaps from the league-wide activity
    # feed, which reports paired sent/received rows for all teams.
    try:
        activity_trades, unmatched_activity = _activity_trade_rows(league, date_weeks)
        for trade in activity_trades:
            signature = sorted((leg["id"], leg["from"], leg["to"]) for leg in trade["legs"])
            match_key = next((key for key, existing in raw_trades.items()
                              if sorted((leg["id"], leg["from"], leg["to"])
                                        for leg in existing["legs"]) == signature), None)
            if match_key is not None:
                raw_trades.pop(match_key, None)
            raw_trades[trade["id"]] = trade
        if unmatched_activity:
            print(f"Could not map {unmatched_activity} ESPN activity trade event(s) to a scoring week")
    except Exception as exc:
        warning = "ESPN's league activity feed could not be read; only trade details returned by its transaction endpoint are shown."
        print(f"League-wide trade activity unavailable: {exc}")

    player_ids = sorted({leg["id"] for trade in raw_trades.values() for leg in trade["legs"]})
    player_data = {}
    if player_ids:
        try:
            fetched = league.player_info(playerId=player_ids)
            if fetched and not isinstance(fetched, list):
                fetched = [fetched]
            for player in fetched or []:
                player_data[str(player.playerId)] = player
        except Exception as exc:
            warning = warning or "Trade names loaded, but ESPN did not return player scoring details."
            print(f"Trade player details unavailable: {exc}")

    result = []
    team_value = defaultdict(float)
    team_wins = defaultdict(int)
    team_losses = defaultdict(int)
    for trade in raw_trades.values():
        by_team = {}
        for tid in trade["participants"]:
            by_team[tid] = {"team": team_names.get(tid, f"Team {tid}"), "incoming": [], "outgoing": []}
        for leg in trade["legs"]:
            p = player_data.get(str(leg["id"]))
            name = str(getattr(p, "name", league.player_map.get(leg["id"], f"Player {leg['id']}")))
            points_after = 0.0
            weekly_points = {}
            recipient_history = {
                int(row["week"]): row
                for row in player_weekly_history.get((str(leg["to"]), leg["id"]), [])
            }
            weekly_started = {}
            weekly_started_points = {}
            if p is not None:
                stats = getattr(p, "stats", {}) or {}
                for scored_week in range(trade["week"] + 1, completed_week + 1):
                    week_points = _safe_float((stats.get(scored_week) or stats.get(str(scored_week)) or {}).get("points"))
                    weekly_points[str(scored_week)] = round(week_points, 2)
                    points_after += week_points
            for scored_week in range(trade["week"] + 1, completed_week + 1):
                recipient_week = recipient_history.get(scored_week, {})
                started = bool(recipient_week.get("started", False))
                weekly_started[str(scored_week)] = started
                weekly_started_points[str(scored_week)] = (
                    round(float(recipient_week["points"]), 2) if started else 0.0
                )
            moved = {"id": leg["id"], "name": name,
                     "photo_url": f"https://a.espncdn.com/i/headshots/nfl/players/full/{leg['id']}.png",
                     "points": round(points_after, 2),
                     "weekly_points": weekly_points,
                     "recipient_team": team_names.get(str(leg["to"]), f"Team {leg['to']}"),
                     "weekly_started": weekly_started,
                     "weekly_started_points": weekly_started_points}
            by_team[leg["to"]]["incoming"].append(moved)
            by_team[leg["from"]]["outgoing"].append(moved)

        denominator = max(completed_week - trade["week"], 0)
        for tid, side in by_team.items():
            incoming_pts = sum(p["points"] for p in side["incoming"])
            outgoing_pts = sum(p["points"] for p in side["outgoing"])
            side["weekly_points"] = []
            for scored_week in range(trade["week"] + 1, completed_week + 1):
                incoming_week = sum(p["weekly_points"].get(str(scored_week), 0.0) for p in side["incoming"])
                outgoing_week = sum(p["weekly_points"].get(str(scored_week), 0.0) for p in side["outgoing"])
                incoming_started = sum(p["weekly_started_points"].get(str(scored_week), 0.0) for p in side["incoming"])
                outgoing_started = sum(p["weekly_started_points"].get(str(scored_week), 0.0) for p in side["outgoing"])
                side["weekly_points"].append({
                    "week": scored_week,
                    "incoming": round(incoming_week, 2),
                    "outgoing": round(outgoing_week, 2),
                    "net": round(incoming_week - outgoing_week, 2),
                    "incoming_started": round(incoming_started, 2),
                    "outgoing_started": round(outgoing_started, 2),
                    "started_net": round(incoming_started - outgoing_started, 2),
                })
            side.update({
                "incoming_points": round(incoming_pts, 2),
                "outgoing_points": round(outgoing_pts, 2),
                "net_points": round(incoming_pts - outgoing_pts, 2),
                "points_per_week": round((incoming_pts - outgoing_pts) / denominator, 2) if denominator else None,
            })
            side["rating"] = _trade_rating(side["points_per_week"])
            if denominator:
                team_value[tid] += (incoming_pts - outgoing_pts) / denominator
            if incoming_pts > outgoing_pts:
                team_wins[tid] += 1
            elif incoming_pts < outgoing_pts:
                team_losses[tid] += 1

        date = datetime.fromtimestamp(trade["date_ms"] / 1000, timezone.utc).strftime("%b %d, %Y").replace(" 0", " ") if trade["date_ms"] else f"Week {trade['week']}"
        result.append({"id": trade["id"], "week": trade["week"], "date": date, "sides": list(by_team.values())})

    if raw_trades and not result:
        warning = warning or "ESPN returned no trade rows with complete player movements."
    if not raw_trades and not warning:
        warning = "No completed trades were returned. If the league has trades, add ESPN_S2 and SWID as GitHub Actions secrets; ESPN may restrict transaction history without them."
    if incomplete_trade_rows:
        warning = (warning + " " if warning else "") + f"{incomplete_trade_rows} trade row(s) had incomplete player movements and were left out; authenticated ESPN cookies may be needed."
    if malformed_weeks:
        skipped = ", ".join(str(week) for week in malformed_weeks)
        warning = (warning + " " if warning else "") + f"Some malformed ESPN transaction rows were skipped for week(s) {skipped}; valid trades from those weeks were still included."

    ordered = sorted(team_names.items(), key=lambda item: (item[1].lower() != "league manager", item[1].lower()))
    ratings = []
    if ordered:
        for tid, name in ordered:
            has_trades = team_wins.get(tid, 0) + team_losses.get(tid, 0) > 0
            label = _trade_rating(team_value.get(tid, 0.0)) if has_trades else "No trades yet"
            ratings.append({"team_id": tid, "team": name, "score": round(team_value.get(tid, 0.0), 2),
                            "wins": team_wins.get(tid, 0), "losses": team_losses.get(tid, 0), "rating": label})
    return result, warning, ratings


def _build_payload(league):
    teams = sorted(league.teams, key=lambda t: (t.team_name.lower() != "league manager", t.team_name.lower()))
    labels = [str(t.team_name) for t in teams]
    team_names = {str(t.team_id): str(t.team_name) for t in teams}
    regular_season_count = int(getattr(league.settings, "reg_season_count", 14))
    schedule_meta = _league_schedule_metadata(league, regular_season_count)
    regular_season_count = schedule_meta["regular_season_count"]
    current_week = int(league.current_week)
    max_week = min(max(current_week, 1), regular_season_count)
    completed_week = min(max(int(league.current_week) - 1, 0), max_week)
    score_rows = []
    position_week = defaultdict(lambda: defaultdict(lambda: {g: 0.0 for g in GROUPS}))
    position_totals = defaultdict(lambda: {g: 0.0 for g in GROUPS})
    position_negative_min = defaultdict(float)
    source_week = defaultdict(lambda: defaultdict(lambda: {source: 0.0 for source in SOURCES}))
    starter_bench_week = defaultdict(dict)
    live_preview_matchups = []
    matchup_history = {}
    current_lineups = {}
    postseason_score_rows = []
    source_audit = Counter()
    acquisition_history = _weekly_transaction_acquisitions(league, max_week)
    player_weekly_history = defaultdict(list)
    player_scoring_history = defaultdict(dict)

    for week in range(1, max_week + 1):
        matchups = league.box_scores(week)
        id_to_source, id_only_source = {}, {}
        try:
                    id_to_source, _ = _week_acquisition_sources(league, week)
        except Exception as exc:
            print(f"Could not load historical acquisition types for week {week}: {exc}")
        week_scores = []
        for box in matchups:
            home_id, away_id = _team_ids(box)
            home_name = str(getattr(getattr(box, "home_team", None), "team_name", ""))
            away_name = str(getattr(getattr(box, "away_team", None), "team_name", ""))
            if not home_name or not away_name:
                continue
            if week == current_week:
                current_lineups[home_name] = getattr(box, "home_lineup", [])
                current_lineups[away_name] = getattr(box, "away_lineup", [])
            matchup_history.setdefault(str(week), []).append({
                    "home_team": home_name,
                    "away_team": away_name,
                    "home": _live_lineup_projection(home_name, getattr(box, "home_lineup", []), week),
                    "away": _live_lineup_projection(away_name, getattr(box, "away_lineup", []), week),
                })
            home_score, away_score = _safe_float(box.home_score), _safe_float(box.away_score)
            score_rows.extend([
                {"week": week, "team": home_name, "opponent": away_name, "score": home_score, "opp": away_score},
                {"week": week, "team": away_name, "opponent": home_name, "score": away_score, "opp": home_score},
            ])
            week_scores.extend([(home_name, home_score, away_score), (away_name, away_score, home_score)])
            for tid, name, lineup in (
                (home_id, home_name, getattr(box, "home_lineup", [])),
                (away_id, away_name, getattr(box, "away_lineup", [])),
            ):
                if week <= completed_week:
                    actual_points = home_score if name == home_name else away_score
                    optimal_points = _optimal_lineup_points(lineup)
                    bench_points = sum(
                        _safe_float(getattr(player, "points", 0))
                        for player in lineup or []
                        if getattr(player, "slot_position", "") == "BE"
                    )
                    starter_bench_week[name][week] = {
                        "actual": actual_points,
                        "bench": bench_points,
                        "optimal": max(actual_points, optimal_points),
                        "left": max(0.0, optimal_points - actual_points),
                    }
                for player in lineup or []:
                    slot = getattr(player, "slot_position", "")
                    points = _safe_float(getattr(player, "points", 0))
                    player_id = int(getattr(player, "playerId", 0) or 0)
                    if week <= completed_week and player_id != 0:
                        player_stats = getattr(player, "stats", {}) or {}
                        weekly_stats = (
                            player_stats.get(week, player_stats.get(str(week), {}))
                            if isinstance(player_stats, dict) else {}
                        )
                        weekly_stats = weekly_stats if isinstance(weekly_stats, dict) else {}
                        projected_value = weekly_stats.get(
                            "projected_points", weekly_stats.get("projectedPoints")
                        )
                        if projected_value is None:
                            projected_value = getattr(player, "projected_points", None)
                        projected_value = _safe_float(projected_value) if projected_value is not None else None
                        # ESPN uses a zero default when a weekly projection is absent.
                        # Treat that as missing so it cannot inflate the projection gap.
                        if projected_value is not None and projected_value <= 0:
                            projected_value = None
                        actual_value = weekly_stats.get("points")
                        actual_value = _safe_float(actual_value) if actual_value is not None else points
                        player_scoring_history[player_id].setdefault(week, {
                            "actual": actual_value,
                            "projected": projected_value,
                            "played": _player_bye_week(player) != week,
                        })
                        player_weekly_history[(str(tid), player_id)].append({
                            "week": week,
                            "points": points,
                            "started": slot not in ("BE", "IR", ""),
                        })
                    pos = _bucket(getattr(player, "position", ""), slot)
                    if pos is None:
                        continue
                    if week <= completed_week:
                        position_negative_min[name] = min(position_negative_min[name], points)
                    position_week[name][week][pos] += points
                    position_totals[name][pos] += points
                    source = (
                        acquisition_history.get(week, {}).get((str(tid), player_id))
                        or id_to_source.get((str(tid), player_id))
                        or _source_bucket(getattr(player, "acquisitionType", ""))
                    )
                    # Any rostered player still lacking an explicit ESPN label,
                    # draft pick, or transaction is treated as a free-agent / waiver
                    # pickup in this standard redraft league instead of showing Unknown.
                    if source == "Unknown":
                        source = "Waivers"
                        source_audit["assumed_waivers"] += 1
                    else:
                        source_audit[source] += 1
                    source_week[name][week][source] += points
        if week > completed_week:
            continue
        if not week_scores or sum(x[1] for x in week_scores) <= 0:
            continue
        league_scores = [score for _, score, _ in week_scores]
        for name, score, opp in week_scores:
            lower = sum(1 for x in league_scores if x < score)
            tied = sum(1 for x in league_scores if x == score)
            expected = (lower + 0.5 * (tied - 1)) / max(len(league_scores) - 1, 1)
            actual = 1.0 if score > opp else (0.5 if score == opp else 0.0)
            row = next(r for r in reversed(score_rows) if r["week"] == week and r["team"] == name)
            row.update({"xw": expected, "actual": actual})

    for week in range(regular_season_count + 1, current_week):
        try:
            for box in league.box_scores(week):
                home_name = str(getattr(getattr(box, "home_team", None), "team_name", ""))
                away_name = str(getattr(getattr(box, "away_team", None), "team_name", ""))
                if home_name and away_name:
                    postseason_score_rows.extend([
                        {"week": week, "team": home_name, "score": _safe_float(box.home_score)},
                        {"week": week, "team": away_name, "score": _safe_float(box.away_score)},
                    ])
        except Exception as exc:
            print(f"Could not load completed playoff scores for week {week}: {exc}")

    # The regular-season loop above is capped at regular_season_count.
    if current_week > max_week:
        try:
            for box in league.box_scores(current_week):
                home_name = str(getattr(getattr(box, "home_team", None), "team_name", ""))
                away_name = str(getattr(getattr(box, "away_team", None), "team_name", ""))
                if not home_name or not away_name:
                    continue
                live_preview_matchups.append({
                    "home_team": home_name,
                    "away_team": away_name,
                    "home": _live_lineup_projection(home_name, getattr(box, "home_lineup", []), current_week),
                    "away": _live_lineup_projection(away_name, getattr(box, "away_lineup", []), current_week),
                })
        except Exception as exc:
            print(f"Could not load current playoff matchup projections for week {current_week}: {exc}")

    live_preview_matchups = matchup_history.get(str(current_week), live_preview_matchups)
    current_rosters = _current_rosters(
        league, completed_week, max_week, acquisition_history,
        player_weekly_history, player_scoring_history,
    )
    histories = {p["id"]: p["weekly_scores"] for rows in current_rosters.values() for p in rows}
    for matchup in live_preview_matchups:
        for key in ("home", "away"):
            name = matchup[key]["team"]
            lineup = current_lineups.get(name)
            if lineup is None:
                continue
            for player in lineup:
                history = {row["week"]: {"points": row["score"], "projected_points": row["projected"]} for row in histories.get(player.playerId, [])}
                player.stats = merge_scoring_history(getattr(player, "stats", {}), history)
            matchup[key] = _live_lineup_projection(name, lineup, current_week)
    df = pd.DataFrame(score_rows)
    if not df.empty and "xw" not in df.columns:
        df["xw"] = pd.NA
        df["actual"] = pd.NA
    completed = df[(df["week"] <= completed_week) & df["xw"].notna()].copy() if not df.empty else pd.DataFrame()
    season = []
    if not completed.empty:
        for name, group in completed.groupby("team"):
            season.append({
                "team": name,
                "games": int(len(group)),
                "points_for": round(float(group["score"].sum()), 2),
                "actual": round(float(group["actual"].sum()), 2),
                "xw": round(float(group["xw"].sum()), 3),
                "xwin_pct": round(float(group["xw"].mean()), 3),
                "luck": round(float(group["actual"].sum() - group["xw"].sum()), 3),
                "weeks": [int(w) for w in group.sort_values("week")["week"].tolist()],
                "cum_xw": [round(float(v), 3) for v in group.sort_values("week")["xw"].cumsum().tolist()],
                "cum_actual": [round(float(v), 3) for v in group.sort_values("week")["actual"].cumsum().tolist()],
                "weekly_xw": {str(int(r.week)): round(float(r.xw), 3) for r in group.itertuples()},
            })
    season_by_team = {r["team"]: r for r in season}
    season.sort(key=lambda r: (r["team"].lower() != "league manager", -r["xw"], r["team"].lower()))

    weekly_results = {name: [] for name in labels}
    team_records = {}
    if not completed.empty:
        for name, group in completed.groupby("team"):
            ordered = group.sort_values("week")
            wins = int((ordered["actual"] == 1).sum())
            ties = int((ordered["actual"] == 0.5).sum())
            losses = int(len(ordered) - wins - ties)
            points_for = float(ordered["score"].sum())
            points_against = float(ordered["opp"].sum())
            games = int(len(ordered))
            team_records[name] = {
                "team": name, "wins": wins, "losses": losses, "ties": ties,
                "games": games, "pct": (wins + 0.5 * ties) / games if games else 0.0,
                "points_for": points_for, "points_against": points_against,
                "point_diff": points_for - points_against,
            }
            weekly_results[name] = [{
                "week": int(row.week), "points_for": round(float(row.score), 2),
                "points_against": round(float(row.opp), 2),
                "point_diff": round(float(row.score - row.opp), 2),
                "outcome": "W" if row.actual == 1 else ("L" if row.actual == 0 else "T"),
            } for row in ordered.itertuples()]

    for name in labels:
        team_records.setdefault(name, {
            "team": name, "wins": 0, "losses": 0, "ties": 0, "games": 0,
            "pct": 0.0, "points_for": 0.0, "points_against": 0.0, "point_diff": 0.0,
        })
    fallback_order = sorted(team_records.values(), key=lambda r: (-r["wins"], r["losses"], -r["points_for"], r["team"].lower()))
    try:
        official_teams = league.standings_weekly(completed_week) if completed_week > 0 else league.standings()
        official_order = [str(team.team_name) for team in official_teams]
    except Exception as exc:
        print(f"Could not load ESPN's weekly tiebreak standings; using points-for fallback: {exc}")
        official_order = [row["team"] for row in fallback_order]
    official_rank = {name: rank for rank, name in enumerate(official_order, 1)}
    leader = min(team_records.values(), key=lambda r: official_rank.get(r["team"], len(labels) + 1))
    standings = []
    for record in sorted(team_records.values(), key=lambda r: official_rank.get(r["team"], len(labels) + 1)):
        recent_results = weekly_results.get(record["team"], [])[-3:]
        recent_wins = sum(row["outcome"] == "W" for row in recent_results)
        recent_losses = sum(row["outcome"] == "L" for row in recent_results)
        recent_ties = sum(row["outcome"] == "T" for row in recent_results)
        standings.append({**record, "espn_rank": official_rank.get(record["team"], len(standings) + 1),
                          "last3_wins": recent_wins, "last3_losses": recent_losses,
                          "last3_ties": recent_ties,
                          "last3_pct": (recent_wins + 0.5 * recent_ties) / len(recent_results) if recent_results else 0.0,
                          "games_back": round(((leader["wins"] - record["wins"]) + (record["losses"] - leader["losses"])) / 2, 1)})

    # Score each result against that week's scoring spread. A win earns quality
    # credit only when the opponent scored above average; a loss is penalized
    # only when the opponent scored below average. Opponent record entering the
    # game adds a modest 0.75–1.25 multiplier.
    quality_by_week = defaultdict(lambda: defaultdict(float))
    quality_rows = {name: {"win_z": [], "loss_z": [], "opp_wins": [], "opp_losses": []} for name in labels}
    if not completed.empty:
        league_by_week = completed.groupby("week")["score"].agg(["mean", "std"])
        for row in completed.sort_values(["week", "team"]).itertuples():
            avg = float(league_by_week.loc[row.week, "mean"])
            spread = float(league_by_week.loc[row.week, "std"])
            z = (float(row.opp) - avg) / (spread if spread and spread > 0 else 1.0)
            previous_opponent_rows = completed[
                (completed["team"] == row.opponent) & (completed["week"] < row.week)
            ]
            if previous_opponent_rows.empty:
                opponent_pct = 0.5
            else:
                opponent_pct = float(previous_opponent_rows["actual"].mean())
            opponent_weight = 0.75 + 0.5 * opponent_pct
            quality = 0.0
            if row.actual == 1:
                quality = max(z, 0.0) * opponent_weight
                quality_rows[row.team]["win_z"].append(max(z, 0.0) * opponent_weight)
                quality_rows[row.team]["opp_wins"].append(float(row.opp))
            elif row.actual == 0:
                quality = -max(-z, 0.0) * opponent_weight
                quality_rows[row.team]["loss_z"].append(-max(-z, 0.0) * opponent_weight)
                quality_rows[row.team]["opp_losses"].append(float(row.opp))
            quality_by_week[row.team][int(row.week)] += quality

    quality_rankings = []
    for name in labels:
        values = quality_rows[name]
        win_quality = sum(values["win_z"]) / len(values["win_z"]) if values["win_z"] else 0.0
        loss_quality = sum(values["loss_z"]) / len(values["loss_z"]) if values["loss_z"] else 0.0
        quality_rankings.append({
            "team": name,
            "opponent_ppg_wins": round(sum(values["opp_wins"]) / len(values["opp_wins"]), 2) if values["opp_wins"] else None,
            "opponent_ppg_losses": round(sum(values["opp_losses"]) / len(values["opp_losses"]), 2) if values["opp_losses"] else None,
            "win_quality": round(win_quality, 3),
            "loss_quality": round(loss_quality, 3),
            "rating": round(win_quality + loss_quality, 3),
        })
    quality_rankings.sort(key=lambda row: (-row["rating"], row["team"].lower()))
    for rank, record in enumerate(quality_rankings, 1):
        record["rank"] = rank

    def normalized(values, value):
        low, high = min(values, default=0.0), max(values, default=0.0)
        return (float(value) - low) / (high - low) if high > low else 0.5

    def power_rankings_for(through_week):
        through = completed[completed["week"] <= through_week] if not completed.empty else pd.DataFrame()
        team_rows = {
            name: (through[through["team"] == name].sort_values("week") if not through.empty else pd.DataFrame())
            for name in labels
        }
        overall_points = {name: float(rows["score"].sum()) if not rows.empty else 0.0 for name, rows in team_rows.items()}
        overall_ppg = {name: float(rows["score"].mean()) if not rows.empty else 0.0 for name, rows in team_rows.items()}
        recent_rows = {name: rows.tail(4) for name, rows in team_rows.items()}
        recent_points = {name: float(rows["score"].sum()) if not rows.empty else 0.0 for name, rows in recent_rows.items()}
        recent_ppg = {name: float(rows["score"].mean()) if not rows.empty else 0.0 for name, rows in recent_rows.items()}
        elo_raw = {name: sum(value for game_week, value in quality_by_week[name].items() if game_week <= through_week)
                   for name in labels}
        overall_pct = {}
        recent_pct = {}
        recent_wins = {}
        recent_losses = {}
        recent_ties = {}
        for name in labels:
            rows = team_rows[name]
            overall_pct[name] = float(rows["actual"].mean()) if not rows.empty else 0.0
            recent = recent_rows[name]
            recent_pct[name] = float(recent["actual"].mean()) if not recent.empty else 0.0
            recent_wins[name] = int((recent["actual"] == 1).sum()) if not recent.empty else 0
            recent_ties[name] = int((recent["actual"] == 0.5).sum()) if not recent.empty else 0
            recent_losses[name] = len(recent) - recent_wins[name] - recent_ties[name]
        point_values = list(overall_ppg.values())
        recent_values = list(recent_ppg.values())
        elo_values = list(elo_raw.values())
        rankings = []
        for name in labels:
            parts = {
                "overall_record_score": overall_pct[name],
                "overall_points_score": normalized(point_values, overall_ppg[name]),
                "recent_record_score": recent_pct[name],
                "recent_points_score": normalized(recent_values, recent_ppg[name]),
                "elo_score": normalized(elo_values, elo_raw[name]),
            }
            score = 100 * (
                0.30 * parts["overall_record_score"]
                + 0.10 * parts["overall_points_score"]
                + 0.30 * parts["recent_record_score"]
                + 0.10 * parts["recent_points_score"]
                + 0.20 * parts["elo_score"]
            )
            rankings.append({
                "team": name, "score": round(score, 2),
                "overall_pct": round(overall_pct[name], 3),
                "overall_points": round(overall_points[name], 2),
                "overall_ppg": round(overall_ppg[name], 2),
                "recent_wins": recent_wins[name], "recent_losses": recent_losses[name],
                "recent_ties": recent_ties[name], "recent_games": len(recent_rows[name]),
                "recent_points": round(recent_points[name], 2),
                "recent_ppg": round(recent_ppg[name], 2),
                "elo_raw": round(elo_raw[name], 3), **{key: round(value, 3) for key, value in parts.items()},
            })
        rankings.sort(key=lambda row: (-row["score"], row["team"].lower()))
        for rank, record in enumerate(rankings, 1):
            record["rank"] = rank
        return rankings

    power_rankings = power_rankings_for(completed_week)
    power_history = [
        {"week": week, "teams": power_rankings_for(week)}
        for week in range(1, completed_week + 1)
    ]

    # Use the in-progress regular-season scores as provisional results so the
    # published playoff picture can move while games are being played.
    bracket_records = {name: dict(record) for name, record in team_records.items()}
    current_week = int(league.current_week)
    regular_season_count = int(getattr(league.settings, "reg_season_count", 14))
    bracket_live_week = None
    if completed_week < current_week <= regular_season_count:
        for row in score_rows:
            if row["week"] != current_week or (row["score"] <= 0 and row["opp"] <= 0):
                continue
            bracket_live_week = current_week
            record = bracket_records[row["team"]]
            record["games"] += 1
            record["points_for"] += row["score"]
            record["points_against"] += row["opp"]
            record["point_diff"] += row["score"] - row["opp"]
            if row["score"] > row["opp"]:
                record["wins"] += 1
            elif row["score"] < row["opp"]:
                record["losses"] += 1
            else:
                record["ties"] += 1
            record["pct"] = (record["wins"] + 0.5 * record["ties"]) / record["games"]
    bracket_records = sorted(bracket_records.values(), key=lambda r: official_rank.get(r["team"], len(labels) + 1))
    try:
        playoff_team_count = max(0, min(len(labels), int(getattr(league.settings, "playoff_team_count", 0) or 0)))
    except (TypeError, ValueError):
        playoff_team_count = 0
    if not playoff_team_count:
        playoff_team_count = max(0, min(len(labels), int(schedule_meta.get("playoff_team_count") or 0)))
    division_by_team = {
        str(team.team_name): getattr(team, "division_id", None)
        for team in teams
    }
    # ESPN leagues with divisions award playoff seeds to division winners
    # before assigning the remaining seeds by the league standings order.
    # This keeps the projected position and bracket aligned for those leagues.
    if playoff_team_count and schedule_meta.get("division_count", 0) > 1:
        rank_by_team = {row["team"]: rank for rank, row in enumerate(bracket_records, 1)}
        division_groups = defaultdict(list)
        for record in bracket_records:
            division_id = division_by_team.get(record["team"])
            if division_id is not None:
                division_groups[str(division_id)].append(record)
        division_winners = [
            min(group, key=lambda row: rank_by_team.get(row["team"], len(labels) + 1))
            for group in division_groups.values()
            if group
        ]
        division_winners.sort(key=lambda row: rank_by_team.get(row["team"], len(labels) + 1))
        # A custom league can have more divisions than playoff spots. In that
        # case only as many division winners as available spots can be promoted.
        division_winners = division_winners[:playoff_team_count]
        winners_by_name = {row["team"]: row for row in division_winners}
        bracket_records = sorted(
            division_winners,
            key=lambda row: rank_by_team.get(row["team"], len(labels) + 1),
        ) + [row for row in bracket_records if row["team"] not in winners_by_name]
    playoff_position_by_team = {
        row["team"]: position for position, row in enumerate(bracket_records, 1)
    }
    for row in standings:
        row["playoff_position"] = playoff_position_by_team.get(row["team"])
    max_final = {}
    current_record_points = {}
    for record in bracket_records:
        remaining = max(0, regular_season_count - int(record.get("games", 0)))
        current_record_points[record["team"]] = float(record["wins"]) + 0.5 * float(record["ties"])
        max_final[record["team"]] = current_record_points[record["team"]] + remaining
    clinching_by_team = {}
    next_bracket_size = 1
    while next_bracket_size < max(1, playoff_team_count):
        next_bracket_size *= 2
    first_round_byes = max(0, next_bracket_size - playoff_team_count)
    for record in bracket_records:
        name = record["team"]
        rivals_matching_floor = sum(
            1 for rival in bracket_records if rival["team"] != name
            and max_final[rival["team"]] >= current_record_points[name]
        )
        teams_certainly_ahead = sum(
            1 for rival in bracket_records if rival["team"] != name
            and current_record_points[rival["team"]] > max_final[name]
        )
        markers = []
        is_eliminated = bool(getattr(next((team for team in teams if str(team.team_name) == name), None), "eliminated", False))
        division_id = division_by_team.get(name)
        division_rivals = [row for row in bracket_records
                           if row["team"] != name and division_by_team.get(row["team"]) == division_id]
        has_divisions = schedule_meta.get("division_count", 0) > 1 and division_id is not None
        division_clinched = has_divisions and all(
            current_record_points[name] > max_final[row["team"]] for row in division_rivals
        )
        division_still_possible = has_divisions and not any(
            current_record_points[row["team"]] > max_final[name] for row in division_rivals
        )
        division_guarantees_berth = (
            division_clinched
            and schedule_meta.get("division_count", 0) <= playoff_team_count
        )
        mathematically_eliminated = (
            playoff_team_count and teams_certainly_ahead >= playoff_team_count
            and not (division_still_possible and schedule_meta.get("division_count", 0) <= playoff_team_count)
        )
        if is_eliminated or mathematically_eliminated:
            markers.append("e")
        else:
            if playoff_team_count and (rivals_matching_floor < playoff_team_count or division_guarantees_berth):
                markers.append("x")
            if division_clinched:
                markers.append("y")
            if playoff_team_count and first_round_byes and rivals_matching_floor < first_round_byes:
                markers.append("z")
        clinching_by_team[name] = markers
    for row in standings:
        row["clinching"] = clinching_by_team.get(row["team"], [])
    playoff_teams = [{"seed": seed, "team": record["team"], "record": f'{record["wins"]}-{record["losses"]}-{record["ties"]}'}
                     for seed, record in enumerate(bracket_records[:playoff_team_count], 1)]
    consolation_teams = [{"seed": seed, "team": record["team"], "record": f'{record["wins"]}-{record["losses"]}-{record["ties"]}'}
                         for seed, record in enumerate(bracket_records[playoff_team_count:], playoff_team_count + 1)]

    multiverse = _simulate_multiverse(
        league, labels, teams, score_rows, completed_week, regular_season_count,
        playoff_team_count, postseason_score_rows,
        {name: record["wins"] for name, record in team_records.items()},
    )

    weeks_for_stats = list(range(1, max_week + 1))
    weekly_positions = {
        name: [{"week": w, **{g: round(position_week[name][w][g], 2) for g in GROUPS}} for w in weeks_for_stats]
        for name in labels
    }
    weekly_sources = {
        name: [{"week": w, **{source: round(source_week[name][w][source], 2) for source in SOURCES}} for w in weeks_for_stats]
        for name in labels
    }
    source_totals = {
        name: {source: round(sum(source_week[name][week][source] for week in weeks_for_stats), 2)
               for source in SOURCES}
        for name in labels
    }
    print(
        "Acquisition source audit: "
        + ", ".join(f"{source}={source_audit.get(source, 0)}" for source in SOURCES)
        + f", assumed-waiver fallback={source_audit.get('assumed_waivers', 0)}"
    )
    starter_bench_weekly = {
        name: [{"week": week, **{key: round(value, 2) for key, value in row.items()}}
               for week, row in sorted(starter_bench_week[name].items())]
        for name in labels
    }
    starter_bench_totals = {}
    for name in labels:
        rows = starter_bench_weekly[name]
        games = len(rows)
        actual = sum(row["actual"] for row in rows)
        bench = sum(row["bench"] for row in rows)
        optimal = sum(row["optimal"] for row in rows)
        left = sum(row["left"] for row in rows)
        starter_bench_totals[name] = {
            "games": games,
            "actual": round(actual, 2),
            "bench": round(bench, 2),
            "optimal": round(optimal, 2),
            "left": round(left, 2),
            "left_ppg": round(left / games, 2) if games else 0.0,
            "actual_ppg": round(actual / games, 2) if games else 0.0,
            "optimal_ppg": round(optimal / games, 2) if games else 0.0,
        }
    heat = {name: [season_by_team.get(name, {}).get("weekly_xw", {}).get(str(w)) for w in range(1, completed_week + 1)] for name in labels}

    live_weeks = []
    for path in ROOT.glob("live_week_*.json"):
        try:
            live_weeks.append(int(path.stem.rsplit("_", 1)[1]))
        except (ValueError, IndexError):
            continue
    live_weeks = sorted(set(live_weeks))

    trades, trade_warning, ratings = _trade_data(league, team_names, completed_week, player_weekly_history)
    return {
        "year": YEAR, "league_id": LEAGUE_ID, "teams": labels, "groups": GROUPS, "sources": SOURCES,
        "current_week": int(league.current_week), "completed_week": completed_week,
        "weeks": weeks_for_stats, "season": season, "heat": heat,
        "standings": standings, "weekly_results": weekly_results,
        "fantasy_multiverse": multiverse,
        "power_rankings": power_rankings, "power_history": power_history,
        "quality_rankings": quality_rankings,
        "playoff_teams": playoff_teams, "playoff_team_count": playoff_team_count,
        "playoff_scenarios": build_scenarios(team_records, [[m["home_team"], m["away_team"]] for m in live_preview_matchups], current_week, completed_week, regular_season_count, playoff_team_count, division_by_team if schedule_meta.get("division_count", 0) > 1 else None),
        "consolation_teams": consolation_teams,
        "playoff_rounds": schedule_meta["playoff_rounds"],
        "playoff_tier_type": schedule_meta.get("playoff_tier_type", ""),
        "division_count": schedule_meta["division_count"],
        "bracket_live_week": bracket_live_week,
        "position_negative_min": dict(position_negative_min),
        "position_totals": {name: position_totals[name] for name in labels},
        "weekly_positions": weekly_positions, "weekly_sources": weekly_sources,
        "source_totals": source_totals,
        "source_audit": dict(source_audit),
        "starter_bench_totals": starter_bench_totals,
        "starter_bench_weekly": starter_bench_weekly,
        "live_weeks": live_weeks,
        "matchup_history": matchup_history,
        "matchup_preview": {"week": current_week, "matchups": live_preview_matchups,
                            "lineup_slot_order": _matchup_lineup_slot_order(league.settings)},
        "trades": trades, "trade_warning": trade_warning,
        "trade_calculator": build_trade_calculator(league, current_rosters, schedule_meta),
        "trade_ratings": ratings,
        "team_abbrevs": {str(t.team_name): str(getattr(t, "team_abbrev", "") or "") for t in teams},
        "rosters": current_rosters,
        "roster_team_ids": {str(t.team_name): str(t.team_id) for t in teams},
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _html(payload):
    data = json.dumps(payload, separators=(",", ":")).replace("</", "<\\/")
    return r'''<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Expected Wins - Fantasy League Dashboard</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js"></script>
<style>.team-buttons{display:flex;gap:7px;flex-wrap:wrap}.team-button{min-width:48px;padding:7px 10px;font-size:13px;font-weight:700}.team-button.active{background:#183820;border-color:#3fb950;color:#9be5aa}.team-button:focus-visible{outline:2px solid var(--blue);outline-offset:2px}.trade-rating{margin-left:8px}.trade-card h3{display:flex;align-items:center;flex-wrap:wrap;gap:8px}.subtabs{display:flex;gap:8px;margin:4px 0 14px;border-bottom:1px solid var(--line)}.subtab{border:0;border-radius:8px 8px 0 0;background:transparent;color:var(--muted);padding:10px 14px;font-weight:700}.subtab.active{color:var(--text);background:var(--panel);border-bottom:2px solid var(--blue)}.league-view,.team-view,.luck-view{display:none}.league-view.active,.team-view.active,.luck-view.active{display:block}#standingsTable th,#standingsTable td,#powerTable th,#powerTable td{text-align:right}#standingsTable th:nth-child(2),#standingsTable td:nth-child(2),#powerTable th:nth-child(2),#powerTable td:nth-child(2){text-align:left;white-space:nowrap}#standingsTable th:nth-child(8),#standingsTable td:nth-child(8),#standingsTable th:nth-child(9),#standingsTable td:nth-child(9){text-align:center}.standings-value{font-weight:700}.sortable{cursor:pointer;user-select:none}.sortable:hover{color:var(--text)}.power-highlight{text-align:center;min-height:22px;color:var(--muted);font-weight:700}.model-details{margin:4px 0 14px;color:var(--muted);font-size:13px}.model-details summary{display:inline-block;color:var(--blue);cursor:pointer;font-weight:650}.model-details p{max-width:900px;line-height:1.5;margin:8px 0 0}.live-team-name{text-align:center;font-size:clamp(20px,3vw,30px);font-weight:800;line-height:1.2;padding:8px 4px;color:var(--text)}.live-team-bottom{padding-top:0}.bracket-scroll{overflow-x:auto;padding:2px 0 10px}.bracket{display:flex;gap:16px;min-width:max-content;align-items:flex-start}.bracket-round{width:250px;display:flex;flex-direction:column;gap:12px}.bracket-round h3{font-size:14px;margin:0;color:var(--muted)}.bracket-round.bracket-final{align-self:center}.bracket-match{border:1px solid var(--line);background:var(--bg);border-radius:10px;overflow:hidden}.bracket-side{padding:9px 11px;border-bottom:1px solid var(--line);font-size:13px}.bracket-side:last-child{border-bottom:0}.bracket-side.muted{color:var(--muted)}</style>
<style>.power-team-dot{display:inline-block;width:12px;height:12px;border-radius:50%;box-shadow:0 0 8px currentColor}.leaderboard-badge-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:20px;align-items:center;justify-items:center;margin:14px 0}.leaderboard-badge{--accent:#f5a623;display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;gap:7px;width:min(100%,260px);aspect-ratio:1;border-radius:50%;padding:22px;background:radial-gradient(circle at 35% 25%,color-mix(in srgb,var(--accent),transparent 75%),transparent 50%),linear-gradient(145deg,#202a36,#10161e);border:2px solid color-mix(in srgb,var(--accent),white 15%);box-shadow:0 0 0 6px color-mix(in srgb,var(--accent),transparent 88%),0 12px 28px #0008}.leaderboard-badge .icon{font-size:34px}.leaderboard-badge .title{color:var(--accent);font-weight:850;letter-spacing:.06em;text-transform:uppercase}.leaderboard-badge .team{font-size:32px;font-weight:900}.leaderboard-badge .metric{font-size:12px;color:#c9d4de}.leaderboard-last .leaderboard-badge{--accent:#f06a6a;width:min(75%,190px);background:radial-gradient(circle at 35% 25%,rgba(248,81,73,.18),transparent 50%),linear-gradient(145deg,#321d22,#1a1318);box-shadow:0 0 0 4px rgba(248,81,73,.08),0 8px 20px #0007}.leaderboard-last .icon{font-size:28px}.leaderboard-last .team{font-size:26px}@media(max-width:900px){.leaderboard-badge-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}@media(max-width:520px){.leaderboard-badge-grid{grid-template-columns:1fr}}</style>
<style>.scroll table th,.scroll table td{text-align:left!important}.ppg{font-size:.82em;color:var(--muted);font-weight:400}.standings-team{font-weight:400;color:var(--text);line-height:1.3}.standings-abbrev{font-size:.82em;color:var(--muted);font-weight:400}.clinching-tags{font-size:.9em;font-weight:800;letter-spacing:.04em;color:var(--gold)}.clinch-legend{font-size:12px;color:var(--muted);margin:0 0 10px}.bracket-round{min-height:240px}.bracket-round h3{line-height:1.4;min-height:44px;white-space:normal}.bracket-round .bracket-date{display:block;font-size:11px;font-weight:500;color:var(--muted)}.multiverse-summary{margin-top:14px}</style>
<style>
:root{color-scheme:dark;--bg:#0f1419;--panel:#161d26;--line:#243040;--muted:#8b98a5;--text:#e6edf3;--blue:#4da3ff;--gold:#f5a623;--green:#3fb950;--red:#f85149}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px system-ui,Segoe UI,Arial,sans-serif}.wrap{max-width:1500px;margin:auto;padding:22px 16px 56px}h1{font-size:27px;margin:0}.sub{color:var(--muted);margin:4px 0 20px}.tabs{display:flex;gap:8px;flex-wrap:wrap;border-bottom:1px solid var(--line);margin-bottom:18px}.tab{background:transparent;color:var(--muted);border:0;border-bottom:3px solid transparent;padding:12px 16px;font-weight:700;font-size:15px;cursor:pointer}.tab.active{color:var(--text);border-color:var(--blue)}.panel{display:none}.panel.active{display:block}.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:18px;margin-bottom:16px;min-width:0}.card h2{font-size:18px;margin:0 0 4px}.card p{font-size:13px;color:var(--muted);margin:0 0 12px}.toolbar{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:10px 0 14px}select,button,input{background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:8px 11px;font:inherit}button{cursor:pointer}.chartbox{height:390px;position:relative}.radar-grid{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:10px}.rcell{background:var(--bg);border:1px solid var(--line);border-radius:12px;padding:10px;min-width:0}.rcell h3{text-align:center;margin:0 0 7px;font-size:14px}.rbox{height:210px;position:relative}.scroll{overflow:auto}table{border-collapse:collapse;table-layout:auto;width:auto;font-size:13px}th,td{text-align:center;padding:8px;border-bottom:1px solid var(--line)}th{color:var(--muted)}td:first-child,th:first-child{text-align:left;white-space:nowrap}.notice{border:1px solid #745d24;background:#2a2418;color:#f3d58b;padding:11px 13px;border-radius:10px;margin:10px 0}.good{border-color:#2c6840;background:#17291c;color:#9be5aa}.trade-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px}.trade-card{background:var(--bg);border:1px solid var(--line);border-radius:12px;padding:14px;margin:10px 0}.trade-card-layout{display:grid;grid-template-columns:minmax(0,1fr) minmax(260px,38%);gap:16px;align-items:center}.trade-card-info{min-width:0}.trade-mini-chart{height:190px;position:relative;min-width:0}.team-trade-chart{height:320px;position:relative}.badge{display:inline-block;border-radius:999px;padding:4px 9px;background:#233141;color:#a8d2ff;font-size:12px;font-weight:700}.badge.gm{background:#183820;color:#8cec9c}.badge.fleeced{background:#3a1d1d;color:#ff9c96}.badge.inmix{background:#25313b;color:#c8d1d9}.player-select{min-height:155px;width:100%}.metric{font-weight:700}.muted{color:var(--muted)}.calculator-result{font-size:17px;margin-top:12px}@media(max-width:760px){.trade-card-layout{grid-template-columns:1fr}.trade-mini-chart{height:210px}}@media(max-width:900px){.radar-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.chartbox{height:330px}}@media(max-width:520px){.wrap{padding:15px 10px}.tab{padding:10px 8px;font-size:13px}.radar-grid{grid-template-columns:1fr}.chartbox{height:290px}.team-trade-chart{height:280px}}
</style><style>
.bracket-scroll.bracket{min-width:0}.trade-card-layout{grid-template-columns:minmax(0,1fr) minmax(390px,1.35fr)}.trade-visuals{display:grid;grid-template-columns:minmax(115px,.45fr) minmax(230px,1fr);gap:12px;align-items:center;min-width:0}.trade-player-flow{display:flex;align-items:center;justify-content:center;gap:7px;min-width:0}.trade-flow-group{display:flex;flex-direction:column;align-items:center;gap:6px;min-width:0}.trade-flow-label{font-size:10px;color:var(--muted);font-weight:700;text-transform:uppercase}.trade-flow-players{display:flex;flex-direction:column;align-items:center;gap:5px}.trade-flow-player{display:flex;flex-direction:column;align-items:center;gap:2px;max-width:70px;text-align:center;font-size:9px;line-height:1.15}.trade-flow-player img,.roster-photo{width:38px;height:38px;object-fit:cover;border-radius:50%;background:#263342;border:1px solid var(--line)}.trade-arrow{font-size:22px;color:var(--blue);font-weight:800}.roster-table th,.roster-table td{text-align:left!important;white-space:nowrap}.roster-table .roster-slot{font-weight:700;color:var(--blue)}.roster-table tr.roster-bench{opacity:.78}.roster-player-cell{display:flex;align-items:center;gap:9px}.roster-bench-start td{border-top:2px solid var(--text)!important}.acquisition-week{font-size:.8em;color:var(--muted)}.roster-photo{display:block;width:42px;height:42px}.roster-empty{padding:18px;color:var(--muted)}
@media(max-width:900px){.trade-card-layout{grid-template-columns:1fr}.trade-visuals{grid-template-columns:minmax(130px,.4fr) minmax(220px,1fr)}}@media(max-width:560px){.trade-visuals{grid-template-columns:1fr}.trade-player-flow{justify-content:flex-start}.trade-flow-players{flex-direction:row;flex-wrap:wrap}.trade-mini-chart{height:210px}}
</style><style>th,td{overflow:visible;text-overflow:clip;white-space:nowrap}#standingsTable th:nth-child(2),#standingsTable td:nth-child(2){text-align:left!important}#standingsTable .playoff-cut td{border-bottom:2px solid var(--blue)!important}.live-chartbox{height:520px}.roster-photo.defense-logo{object-fit:contain;background:#fff;padding:3px}.roster-bench-start td{border-top:2px solid var(--blue)}@media(max-width:900px){.live-chartbox{height:440px}}@media(max-width:560px){.live-chartbox{height:360px}}</style><style>
.sd-trigger{border:0;background:transparent;color:inherit;padding:0;font:inherit;text-align:left;text-decoration:underline dotted;text-underline-offset:3px;cursor:help}.sd-trigger:hover,.sd-trigger:focus-visible{color:var(--blue);outline:none}.sd-popover{position:fixed;z-index:10000;display:none;width:min(620px,calc(100vw - 24px));padding:14px;background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:0 14px 42px rgba(0,0,0,.45)}.sd-popover.active{display:block}.sd-popover{box-sizing:border-box;max-height:calc(100vh - 24px);max-height:calc(100dvh - 24px);overflow-y:auto;overscroll-behavior:contain}.sd-popover-header{display:flex;align-items:center;justify-content:space-between;gap:12px;position:sticky;top:0;background:var(--panel);padding:2px 0 8px;z-index:1}.sd-popover h3{font-size:15px;margin:0;min-width:0;overflow-wrap:anywhere}.sd-close{min-width:64px;min-height:44px;flex-shrink:0;cursor:pointer;font-size:13px;font-weight:700}.sd-backdrop{display:none;position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:9999}.sd-backdrop.active{display:block}body.sd-modal-open{overflow:hidden}@media(max-width:640px){.sd-popover{left:0!important;right:0!important;top:auto!important;bottom:0;width:100%;max-height:88vh;max-height:88dvh;border-radius:18px 18px 0 0;padding:14px max(14px,env(safe-area-inset-right)) max(18px,env(safe-area-inset-bottom)) max(14px,env(safe-area-inset-left));box-shadow:0 -10px 40px rgba(0,0,0,.45)}.sd-popover-header{top:0}.sd-popover h3{font-size:16px}.sd-popover .sd-summary{font-size:13px}.sd-popover .sd-chartbox{height:250px;min-height:220px}.sd-trigger{min-height:44px;min-width:44px;padding:6px 2px;cursor:pointer}}.sd-summary{font-size:12px;color:var(--muted);line-height:1.45;margin-bottom:8px}.sd-chartbox{height:245px}.sd-empty{font-size:13px;color:var(--muted);padding:16px 4px}.bracket-note{padding:8px 11px;border-top:1px solid var(--line);font-size:11px;color:var(--muted);white-space:normal}
.roster-table th{white-space:normal!important;overflow:visible;text-overflow:clip;line-height:1.2;vertical-align:bottom}
.roster-table td:first-child{overflow:visible;text-overflow:clip}
.roster-player-cell{min-width:0}
#rosterStatsTable .roster-player-name{white-space:nowrap}
.matchup-lineups{margin-top:12px;min-width:0}.matchup-mirror-scroll{overflow-x:auto;border:1px solid var(--line);border-radius:10px}.matchup-mirror{table-layout:auto;width:auto;max-width:100%;min-width:0;font-size:12px;margin-inline:auto}.matchup-mirror caption{padding:8px;color:var(--muted);text-align:left}.matchup-mirror th,.matchup-mirror td{padding:7px 6px;white-space:normal;overflow:visible}.matchup-mirror .matchup-home{background:rgba(77,163,255,.08)}.matchup-mirror .matchup-away{background:rgba(245,166,35,.08)}.matchup-mirror th:nth-child(3),.matchup-mirror td:nth-child(3){border-right:2px solid var(--muted)}.matchup-mirror thead tr:first-child th:first-child{border-right:2px solid var(--muted)}.matchup-player-display{display:flex;align-items:center;gap:6px;line-height:1.3}.matchup-full-name,.matchup-short-name{overflow-wrap:anywhere}.matchup-short-name{display:none}.matchup-away .matchup-player-display{flex-direction:row-reverse;text-align:right}.matchup-photo{width:26px;height:26px;flex:none;object-fit:cover;border-radius:50%;background:var(--panel)}.matchup-mirror .matchup-points,.matchup-mirror .matchup-slot{white-space:nowrap;text-align:center!important;font-variant-numeric:tabular-nums}.matchup-mirror .matchup-points{font-weight:700}.matchup-mirror tfoot th{border-top:2px solid var(--line);border-right:0}.matchup-mirror tfoot th:nth-child(2){border-right:2px solid var(--muted)}.matchup-projection-chartbox{height:330px;position:relative}.matchup-projection-note{font-size:12px;color:var(--muted);margin:5px 0 8px}.matchup-lineup-empty{font-size:13px;color:var(--muted);padding:8px 0}@media(max-width:650px){.matchup-projection-chartbox{height:280px}.matchup-mirror{font-size:11px}.matchup-mirror th,.matchup-mirror td{padding:6px 3px}.matchup-player-display{gap:3px}.matchup-photo{width:18px;height:18px}.matchup-full-name{display:none}.matchup-short-name{display:inline}.matchup-mirror .matchup-slot{font-size:10px}}

</style><style>
.trade-flow-player img,.trade-flow-player .roster-photo{border:2px solid var(--blue)}.trade-sent .trade-flow-player img,.trade-sent .trade-flow-player .roster-photo{border-color:var(--gold)}
/* Let each column follow its content instead of distributing spare card width. */
.scroll table{table-layout:auto;width:auto;min-width:0;max-width:none}
.scroll th,.scroll td{overflow:visible;text-overflow:clip;white-space:nowrap;vertical-align:middle;font-variant-numeric:tabular-nums}
.scroll th{white-space:normal;vertical-align:bottom}
.table-heading{display:block;max-inline-size:14ch;white-space:normal;line-height:1.3}
.ppg{display:block;white-space:nowrap;line-height:1.35}
.standings-abbrev::before{content:' ('}.standings-abbrev::after{content:')'}
@media(max-width:700px){
.scroll th,.scroll td{padding:8px 6px}
.table-heading{max-inline-size:10ch}
#standingsTable .standings-full-name{display:none}
#standingsTable .standings-abbrev{font-size:1em;color:var(--text)}
#standingsTable .standings-abbrev::before,#standingsTable .standings-abbrev::after{content:none}
#rosterStatsTable .roster-player-name{max-inline-size:14ch;white-space:normal;overflow-wrap:normal}
.roster-player-cell{gap:6px}
.roster-player-cell .roster-photo{width:28px;height:28px;flex:none}
}

</style><style>__DASHBOARD_MOBILE_CSS__</style><style>__TRADE_CALCULATOR_CSS__</style></head><body><main class="wrap">
<style>.dashboard-header{display:flex;align-items:center;justify-content:space-between;gap:20px;flex-wrap:wrap}.dashboard-header h1{flex:0 1 auto}.global-team-control{flex:1 1 450px;max-width:780px}.global-team-control>span{display:block;font-size:12px;color:var(--muted);margin-bottom:6px}.global-team-control .team-buttons{justify-content:flex-end}#globalTeamLabel{text-align:right}@media(max-width:700px){.global-team-control{flex-basis:100%;max-width:100%}.global-team-control .team-buttons{justify-content:flex-start}#globalTeamLabel{text-align:left}}</style>
<header class="dashboard-header"><h1>Fielding of (football) dreams</h1><div class="global-team-control"><span id="globalTeamLabel">Select team across charts</span><div id="globalTeams" class="team-buttons" role="group" aria-labelledby="globalTeamLabel"></div></div></header><div class="sub" id="subtitle"></div>
<nav class="tabs" role="tablist" aria-label="Dashboard sections">
<button class="tab active" data-tab="league" role="tab" aria-selected="true">League Stats</button><button class="tab" data-tab="live" role="tab" aria-selected="false">Matchup stats</button><button class="tab" data-tab="team" role="tab" aria-selected="false">Team Stats</button><button class="tab" data-tab="luck" role="tab" aria-selected="false">Luck Stats</button><button class="tab" data-tab="trades" role="tab" aria-selected="false">Trades</button><button class="tab" data-tab="leaderboard" role="tab" aria-selected="false">Leaderboard</button></nav>

<section class="panel active" id="panel-league" role="tabpanel">
<div class="subtabs" role="tablist" aria-label="League statistics"><button class="subtab league-subtab active" type="button" data-league-view="standings" aria-selected="true">Standings</button><button class="subtab league-subtab" type="button" data-league-view="power" aria-selected="false">Power Rankings</button><button class="subtab league-subtab" type="button" data-league-view="playoffs" aria-selected="false">Playoffs</button></div>
<section class="league-view active" id="league-view-standings"><article class="card"><h2>League Standings</h2><p>Completed regular-season record, points for, points against, and point differential. Points columns use a red-to-green scale centered on the league average.</p><p class="clinch-legend">Team markers: x clinched playoff berth · y clinched division · z clinched first-round bye · e eliminated. Markers follow common NFL standings shorthand.</p><div class="scroll"><table id="standingsTable"></table></div></article></section>
<section class="league-view" id="league-view-power"><article class="card"><h2>Power Rankings</h2><p class="model-details">Score weights: 30% overall record, 30% record in the last 4 games, 10% overall points per game, 10% points per game in the last 4 games, and 20% quality Elo. Quality Elo rewards wins over above-average scoring opponents, penalizes losses to below-average scoring opponents, stays neutral for easy wins and quality losses, and slightly favors opponents with better records entering that game.</p><div class="chartbox"><canvas id="powerHistoryChart"></canvas></div><div id="powerHighlight" class="power-highlight">Hover over or click a line to highlight a team.</div><div class="toolbar"><span>Week:</span><div id="powerWeeks" class="team-buttons" aria-label="Choose power ranking week"></div></div><div class="scroll"><table id="powerTable"></table></div></article></section>
<section class="league-view" id="league-view-playoffs"><article class="card"><h2>Playoff Bracket If the Season Ended Today</h2><p id="playoffBracketNote">Projected seeds use current standings, including live regular-season scores when available.</p><h3>Winners Bracket</h3><div id="playoffBracket" class="bracket-scroll"></div><h3 id="consolationBracketHeading">Consolation Ladder</h3><div id="consolationBracket" class="bracket-scroll"></div></article><article class="card"><h2>Live clinch/elimination scenarios</h2><div id="playoffScenarios" aria-live="polite"></div></article></section>
</section>

<section class="panel" id="panel-team" role="tabpanel">
<div class="subtabs" role="tablist" aria-label="Team statistics"><button class="subtab team-subtab active" type="button" data-team-view="position" aria-selected="true">Positional Breakdown</button><button class="subtab team-subtab" type="button" data-team-view="acquisition" aria-selected="false">Acquisitional Breakdown</button><button class="subtab team-subtab" type="button" data-team-view="starters" aria-selected="false">Starters vs. Bench</button><button class="subtab team-subtab" type="button" data-team-view="differential" aria-selected="false">Win/Loss Differential</button><button class="subtab team-subtab" type="button" data-team-view="roster" aria-selected="false">Rosters</button></div>
<section class="team-view active" id="team-view-position">
<article class="card"><h2>6-axis position breakdown</h2><p>Starter points grouped by each player's position. Players in FLEX count toward their own position.</p><div id="radars" class="radar-grid"></div></article>
<article class="card"><h2>Total points by position · all teams</h2><div class="chartbox"><canvas id="positionTotalsChart"></canvas></div></article>
<article class="card"><h2>Weekly points by position</h2><div class="toolbar"><span>Team:</span><div id="positionTeams" class="team-buttons" aria-label="Choose team"></div></div><div class="chartbox"><canvas id="positionChart"></canvas></div></article>
<article class="card"><h2>Total points by position</h2><div class="scroll"><table id="positionTotalsTable"></table></div></article>
</section>
<section class="team-view" id="team-view-acquisition"><article class="card"><h2>Total points by acquisition · all teams</h2><div class="chartbox"><canvas id="sourceTotalsChart"></canvas></div></article><article class="card"><h2>Weekly points by acquisition</h2><div class="toolbar"><span>Team:</span><div id="sourceTeams" class="team-buttons" aria-label="Choose team"></div></div><div class="chartbox"><canvas id="sourceChart"></canvas></div></article><article class="card"><h2>Total points by acquisition</h2><div class="scroll"><table id="sourceTotalsTable"></table></div></article></section>
<section class="team-view" id="team-view-starters"><article class="card"><h2>Starter lineup summary · all teams</h2><div class="scroll"><table id="starterBenchTable"></table></div></article><article class="card"><h2>Actual vs. Optimal Lineup Points</h2><div class="chartbox"><canvas id="actualOptimalChart"></canvas></div></article><article class="card"><h2>Starter and bench points · all teams</h2><div class="chartbox"><canvas id="starterBenchPointsChart"></canvas></div></article></section>
<section class="team-view" id="team-view-differential">
<article class="card"><h2>Win/Loss Differential</h2><p>Weekly points scored minus points allowed. Wins are green and losses are red; bars are centered at zero.</p><div class="toolbar"><span>Team:</span><div id="differentialTeams" class="team-buttons" aria-label="Choose team"></div></div><div class="chartbox"><canvas id="differentialChart"></canvas></div></article>
<article class="card"><h2>Average Win/Loss Differential</h2><p>Average point differential in wins is right of zero in green; losses extend left of zero in red.</p><div class="chartbox"><canvas id="overallDifferentialChart"></canvas></div></article>
</section>
 <section class="team-view" id="team-view-roster"><article class="card"><h2>Rosters</h2><div class="toolbar"><span>Team:</span><div id="rosterTeams" class="team-buttons" aria-label="Choose roster team"></div></div><div class="scroll"><table id="rosterStatsTable"></table></div></article></section>
</section>

<section class="panel" id="panel-luck" role="tabpanel">
<div class="subtabs" role="tablist" aria-label="Luck statistics"><button class="subtab luck-subtab active" type="button" data-luck-view="luck" aria-selected="true">Luck</button><button class="subtab luck-subtab" type="button" data-luck-view="quality" aria-selected="false">Win/Loss Quality</button><button class="subtab luck-subtab" type="button" data-luck-view="multiverse" aria-selected="false">Fantasy Multiverse</button></div>
<section class="luck-view active" id="luck-view-luck">
<article class="card"><h2>Expected wins and actual wins</h2><p>Expected wins compare each team's score with every other team that week. The shaded gap shows schedule luck.</p><div class="toolbar"><span>Team:</span><div id="luckTeams" class="team-buttons" aria-label="Choose team"></div><span id="luckNote" class="muted"></span></div><div class="chartbox"><canvas id="luckLine"></canvas></div></article>
<article class="card"><h2>Schedule luck (actual wins minus expected wins)</h2><p>Positive means a team won more often than its points would predict against the league; negative means fewer.</p><div class="chartbox"><canvas id="luckBars"></canvas></div></article>
<article class="card"><h2>Weekly expected win share</h2><p>Each cell is the share of league teams outscored that week. 1.00 is the top score.</p><div class="scroll"><table id="heat"></table></div></article>
</section>
<section class="luck-view" id="luck-view-quality"><article class="card"><h2>Win/Loss Quality</h2><div class="scroll"><table id="qualityTable"></table></div></article></section>
<section class="luck-view" id="luck-view-multiverse">
<article class="card multiverse-summary"><h2>Actual wins in the schedule multiverse</h2><div class="scroll"><table id="multiverseSummaryTable"></table></div></article>
<article class="card"><h2>Fantasy Multiverse</h2><p>Win distributions compare each team’s actual weekly scores against 20,000 sampled valid schedules. Teams face every opponent once, then repeat the same early-season opponents for the remaining regular-season weeks.</p><div class="toolbar"><span>Team:</span><div id="multiverseTeams" class="team-buttons" aria-label="Choose multiverse team"></div><span id="multiverseTeamLabel" class="muted"></span></div><div class="chartbox"><canvas id="multiverseTeamChart"></canvas></div></article>
<article class="card"><h2>All Teams’ Win Distributions</h2><div id="multiverseAllLabel" class="power-highlight">Hover over or click a line to highlight a team.</div><div class="chartbox"><canvas id="multiverseAllChart"></canvas></div></article>
<article class="card"><h2>First Place Across Schedules</h2><div class="chartbox"><canvas id="multiverseFirstPie"></canvas></div></article>
</section>
</section>

<section class="panel" id="panel-live" role="tabpanel">
 <article class="card"><h2>Upcoming Matchup</h2><p>Choose a matchup and week to update the starter projections, projected team totals, and live win probability together.</p><div class="toolbar"><span>Matchup:</span><div id="liveMatchups" class="team-buttons" aria-label="Choose matchup"></div></div><div class="toolbar"><span>Week:</span><div id="liveWeeks" class="team-buttons" aria-label="Choose week"></div></div><div id="liveLineups" class="matchup-lineups"></div></article>
 <article class="card" id="projectionCard"><h2>Projected team point totals</h2><p>Team totals sum simulated individual lognormal scores, retaining observed zero/negative outcomes when history is available. A sum can look bell-shaped but is not exactly normal. Dashed lines mark current projected finishes: actual points plus simulated remaining points. Refreshes with each live snapshot.</p><div id="liveProjectionNote" class="matchup-projection-note"></div><div class="matchup-projection-chartbox"><canvas id="liveProjectionChart"></canvas></div></article>
 <article class="card"><h2>Live win probability</h2><p id="liveNote" class="muted">No live snapshots recorded for this matchup yet.</p><div id="liveTopTeam" class="live-team-name live-team-top"></div><div class="chartbox live-chartbox"><canvas id="liveChart"></canvas></div><div id="liveBottomTeam" class="live-team-name live-team-bottom"></div></article>
</section>

<section class="panel" id="panel-trades" role="tabpanel">
<div class="subtabs" role="tablist" aria-label="Trades"><button class="subtab trades-subtab active" type="button" data-trades-view="history" aria-selected="true">Trade History</button><button class="subtab trades-subtab" type="button" data-trades-view="calculator" aria-selected="false">Trade Calculator</button><button class="subtab trades-subtab" type="button" data-trades-view="suggestions" aria-selected="false">Suggested Trades</button></div>
<section class="trades-view active" id="trades-view-history"><article class="card"><h2>Trades by team</h2><p>Received players are blue; sent players are orange. Graphs sum all received and sent players. Green shading indicates positive raw trade yield; red indicates negative yield.</p><div class="toolbar"><span>Team:</span><div id="tradeTeams" class="team-buttons" aria-label="Choose team"></div><span id="teamRating"></span></div><div id="tradeNotice" class="notice" style="display:none"></div><h3 id="teamTradeTitle"></h3><div class="team-trade-chart"><canvas id="teamTradeChart"></canvas></div><div id="teamTrades"></div></article></section>
<section class="trades-view" id="trades-view-calculator"><article class="card"><div id="tradeCalculator"></div></article></section>
<section class="trades-view" id="trades-view-suggestions"><article class="card"><div id="suggestedTrades"></div></article></section></section>
<section class="panel" id="panel-leaderboard" role="tabpanel"><article class="card"><h2>Leaderboard</h2><div class="leaderboard-badge-grid" id="leaderboardWinners"></div><div class="leaderboard-badge-grid leaderboard-last" id="leaderboardLast"></div></article></section>
<div class="sub" id="updated"></div>
</main><script>
const D=__DATA__;
document.getElementById('subtitle').textContent=`${D.year} season · ${D.completed_week} completed week${D.completed_week===1?'':'s'} · ESPN league ${D.league_id}`;
document.getElementById('updated').textContent='Dashboard built '+new Date(D.generated_at).toLocaleString();
Chart.defaults.color='#c9d4de';Chart.defaults.borderColor='#243040';
const colors=['#4da3ff','#f5a623','#3fb950','#da70d6','#f85149','#a7b3c2'];
function fillTeams(id, list=D.teams){const s=document.getElementById(id);s.replaceChildren(...list.map(n=>{const o=document.createElement('option');o.value=n;o.textContent=n;return o;}));}
function teamAbbrev(team){const exact=D.team_abbrevs?.[team];if(exact)return exact;return team.split(/\s+/).map(w=>w[0]||'').join('').slice(0,5).toUpperCase();}
const teamControls=new Map();
function fillTeamButtons(id,onChange,initial=D.teams[0]){const host=document.getElementById(id);const buttons=new Map();let selected=initial;D.teams.forEach(team=>{const b=document.createElement('button');b.type='button';b.className='team-button';b.textContent=teamAbbrev(team);b.title=team;b.setAttribute('aria-label',team);b.setAttribute('aria-pressed','false');b.addEventListener('click',()=>choose(team));host.append(b);buttons.set(team,b);});function choose(team){if(!buttons.has(team))return;selected=team;buttons.forEach((b,n)=>{const active=n===team;b.classList.toggle('active',active);b.setAttribute('aria-pressed',String(active));});onChange(team);}choose(selected);const control={value:()=>selected,choose};teamControls.set(id,control);return control;}
document.querySelectorAll('.tab').forEach(btn=>btn.addEventListener('click',()=>{document.querySelectorAll('.tab').forEach(x=>{const active=x===btn;x.classList.toggle('active',active);x.setAttribute('aria-selected',active)});document.querySelectorAll('.panel').forEach(p=>p.classList.toggle('active',p.id==='panel-'+btn.dataset.tab));requestAnimationFrame(()=>document.querySelectorAll('.panel.active canvas').forEach(c=>Chart.getChart(c)?.resize()));}));
 const radars=document.getElementById('radars');const maxima=D.groups.map(g=>Math.max(1,...D.teams.map(t=>D.position_totals[t][g]||0)));const normalized=a=>a.map((v,i)=>100*v/maxima[i]);
 D.teams.forEach((team,i)=>{const cell=document.createElement('div');cell.className='rcell';const title=document.createElement('h3');title.textContent=teamAbbrev(team);title.title=team;const box=document.createElement('div');box.className='rbox';const cv=document.createElement('canvas');box.append(cv);cell.append(title,box);radars.append(cell);new Chart(cv,{type:'radar',data:{labels:D.groups.map((g,j)=>[g,'(max '+maxima[j].toFixed(0)+')']),datasets:[{label:teamAbbrev(team),data:normalized(D.groups.map(g=>D.position_totals[team][g]||0)),borderColor:colors[0],backgroundColor:'rgba(77,163,255,.28)',borderWidth:2},{label:'League avg',data:normalized(D.groups.map(g=>D.teams.reduce((s,t)=>s+(D.position_totals[t][g]||0),0)/D.teams.length)),borderColor:'#8b98a5',borderDash:[5,4],backgroundColor:'transparent',pointRadius:0}]},options:{maintainAspectRatio:false,plugins:{legend:{display:false},tooltip:{callbacks:{label:c=>c.dataset.label+': '+(c.datasetIndex===0?(D.position_totals[team][D.groups[c.dataIndex]]||0):(D.teams.reduce((s,t)=>s+(D.position_totals[t][D.groups[c.dataIndex]]||0),0)/D.teams.length)).toFixed(1)+' pts'}}},scales:{r:{min:0,max:100,ticks:{display:false},grid:{color:'#243040'},angleLines:{color:'#243040'}}}}});});

const positionGroups=['DEF',...D.groups.filter(group=>group!=='DEF')];
const positionRows=D.teams.flatMap(team=>D.weekly_positions[team]||[]);
const positionAxisMax=Math.max(20,Math.ceil(Math.max(0,...positionRows.map(row=>positionGroups.reduce((sum,group)=>sum+Math.max(0,Number(row[group]||0)),0)))/20)*20);
const positionAxisMin=Math.min(0,Math.floor(Math.min(0,...positionRows.map(row=>positionGroups.reduce((sum,group)=>sum+Math.min(0,Number(row[group]||0)),0)))/20)*20);
function setTableHeading(cell,value){const label=document.createElement('span');label.className='table-heading';if(String(value).includes('Δ̅')){const mean=document.createElement('span');mean.className='mean-delta';mean.textContent='Δ';label.append(mean,document.createTextNode(String(value).replace('Δ̅','')));}else label.textContent=value;cell.append(label);}
function setTableCellText(cell,value){const text=String(value??'');const match=text.match(/^(.*?)(\s+\([^()]*\bPPG\))$/);if(!match){cell.textContent=text;return;}const main=document.createElement('span');main.textContent=match[1];const ppg=document.createElement('span');ppg.className='ppg';ppg.textContent=match[2];cell.append(main,ppg);}
function renderSortableStatsTable(id,columns,rows,initialSortKey=columns[0].key,initialDirection=1){const table=document.getElementById(id);let sortKey=initialSortKey,direction=initialDirection;function draw(){const ordered=[...rows].sort((a,b)=>{const left=a[sortKey],right=b[sortKey];return (typeof left==='number'&&typeof right==='number'?direction*(left-right):direction*String(left??'').localeCompare(String(right??'')))||String(a.team).localeCompare(String(b.team));});table.replaceChildren();const head=document.createElement('tr');columns.forEach(column=>{const th=document.createElement('th');th.className='sortable';setTableHeading(th,column.label+(column.key===sortKey?(direction<0?' ▼':' ▲'):''));th.title='Sort by '+column.label;th.addEventListener('click',()=>{if(sortKey===column.key)direction*=-1;else{sortKey=column.key;direction=column.key==='team'?1:-1;}draw();});head.append(th);});table.append(head);ordered.forEach(row=>{const tr=document.createElement('tr');columns.forEach(column=>{const td=document.createElement('td');setTableCellText(td,column.render?column.render(row):row[column.key]);if(column.key==='team')td.title=row.team;if(column.cellStyle)column.cellStyle(td,row);tr.append(td);});table.append(tr);});}draw();}
const positionStatRows=D.teams.map(team=>{const played=(D.weekly_positions[team]||[]).filter(row=>positionGroups.reduce((sum,group)=>sum+Math.abs(Number(row[group]||0)),0)>0).length||1;const row={team};positionGroups.forEach(group=>{row[group]=Number(D.position_totals[team]?.[group]||0);row[group+'_display']=`${row[group].toFixed(1)} (${(row[group]/played).toFixed(1)} PPG)`;});return row;});
renderSortableStatsTable('positionTotalsTable',[{key:'team',label:'Team',render:row=>teamAbbrev(row.team)},...positionGroups.map(group=>({key:group,label:group,render:row=>row[group+'_display']}))],positionStatRows);
new Chart(document.getElementById('positionTotalsChart'),{type:'bar',data:{labels:D.teams.map(teamAbbrev),datasets:positionGroups.map(group=>({label:group,data:D.teams.map(team=>Number(D.position_totals[team]?.[group]||0)),backgroundColor:colors[D.groups.indexOf(group)]}))},options:{maintainAspectRatio:false,plugins:{legend:{position:'bottom'},tooltip:{callbacks:{title:items=>items.length?D.teams[items[0].dataIndex]:''}},},scales:{x:{stacked:true},y:{stacked:true,beginAtZero:true,title:{display:true,text:'Fantasy points'}}}}});
const posChart=new Chart(document.getElementById('positionChart'),{type:'bar',data:{labels:D.weeks.map(w=>'W'+w),datasets:positionGroups.map((g)=>({label:g,data:[],backgroundColor:colors[D.groups.indexOf(g)]}))},options:{maintainAspectRatio:false,plugins:{title:{display:true,text:''}},interaction:{mode:'index',intersect:false},scales:{x:{stacked:true},y:{stacked:true,beginAtZero:false,min:positionAxisMin,max:positionAxisMax,title:{display:true,text:'Fantasy points'}}}}});
function showPosition(t){const rows=D.weekly_positions[t]||[];posChart.options.plugins.title.text=teamAbbrev(t);posChart.data.datasets.forEach((ds,i)=>ds.data=rows.map(r=>r[positionGroups[i]]||0));posChart.options.scales[posChart.options.indexAxis==='y'?'x':'y'].min=Math.min(0,D.position_negative_min?.[t]||0,...rows.map(row=>positionGroups.reduce((sum,g)=>sum+Math.min(0,Number(row[g]||0)),0)));posChart.update();}
const positionButtons=fillTeamButtons('positionTeams',showPosition);
const sourceColors={Drafted:'#4da3ff',Traded:'#da70d6',Waivers:'#f5a623'};
const sourceStatRows=D.teams.map(team=>{const games=Math.max(1,Number(D.completed_week)||0);const row={team};D.sources.forEach(source=>{row[source]=Number(D.source_totals?.[team]?.[source]||0);row[source+'_display']=`${row[source].toFixed(1)} (${(row[source]/games).toFixed(1)} PPG)`;});return row;});
renderSortableStatsTable('sourceTotalsTable',[{key:'team',label:'Team',render:row=>teamAbbrev(row.team)},...D.sources.map(source=>({key:source,label:source,render:row=>row[source+'_display']}))],sourceStatRows);
new Chart(document.getElementById('sourceTotalsChart'),{type:'bar',data:{labels:D.teams.map(teamAbbrev),datasets:D.sources.map(source=>({label:source,data:D.teams.map(team=>Number(D.source_totals?.[team]?.[source]||0)),backgroundColor:sourceColors[source]}))},options:{maintainAspectRatio:false,plugins:{legend:{position:'bottom'},tooltip:{callbacks:{title:items=>items.length?D.teams[items[0].dataIndex]:''}}},scales:{x:{stacked:true},y:{stacked:true,beginAtZero:true,min:0,title:{display:true,text:'Fantasy points'}}}}});
const sourceChart=new Chart(document.getElementById('sourceChart'),{type:'bar',data:{labels:D.weeks.map(w=>'W'+w),datasets:D.sources.map(source=>({label:source,data:[],backgroundColor:sourceColors[source]}))},options:{maintainAspectRatio:false,plugins:{title:{display:true,text:''}},interaction:{mode:'index',intersect:false},scales:{x:{stacked:true},y:{stacked:true,beginAtZero:true,min:0,max:positionAxisMax,title:{display:true,text:'Fantasy points'}}}}});
function showSource(team){const rows=D.weekly_sources[team]||[];sourceChart.options.plugins.title.text=teamAbbrev(team);sourceChart.data.datasets.forEach((dataset,index)=>dataset.data=rows.map(row=>row[D.sources[index]]||0));sourceChart.update();}
const sourceButtons=fillTeamButtons('sourceTeams',showSource);
const starterBenchRows=D.teams.map(team=>{const values=D.starter_bench_totals?.[team]||{actual:0,bench:0,optimal:0,left:0,left_ppg:0,actual_ppg:0,optimal_ppg:0,games:0};return{team,...values,optimal_pct:values.optimal>0?100*values.actual/values.optimal:0};});
const realizationMin=Math.min(...starterBenchRows.map(row=>row.optimal_pct));
renderSortableStatsTable('starterBenchTable',[{key:'team',label:'Team',render:row=>teamAbbrev(row.team)},{key:'actual',label:'Actual points (PPG)',render:row=>`${row.actual.toFixed(1)} (${row.actual_ppg.toFixed(1)} PPG)`},{key:'bench',label:'Bench points',render:row=>row.bench.toFixed(1)},{key:'optimal',label:'Optimal lineup points (PPG)',render:row=>`${row.optimal.toFixed(1)} (${row.optimal_ppg.toFixed(1)} PPG)`},{key:'optimal_pct',label:'Realization of Optimal',render:row=>`${row.optimal_pct.toFixed(1)}%`,cellStyle:(cell,row)=>{const hue=realizationMin>=100?120:120*(row.optimal_pct-realizationMin)/Math.max(1,100-realizationMin);cell.style.color=`hsl(${Math.max(0,Math.min(120,hue))},90%,58%)`;cell.style.fontWeight='700';}}],starterBenchRows,'optimal_pct',-1);
new Chart(document.getElementById('actualOptimalChart'),{type:'bar',data:{labels:D.teams.map(teamAbbrev),datasets:[{label:'Actual points',data:starterBenchRows.map(row=>row.actual),backgroundColor:'#4da3ff',stack:'lineup'},{label:'Optimal points added',data:starterBenchRows.map(row=>Math.max(0,row.optimal-row.actual)),backgroundColor:'#f5a623',stack:'lineup'}]},options:{maintainAspectRatio:false,plugins:{legend:{position:'bottom'},tooltip:{callbacks:{title:items=>items.length?D.teams[items[0].dataIndex]:''}}},scales:{x:{stacked:true},y:{stacked:true,beginAtZero:true,title:{display:true,text:'Fantasy points'}}}}});
const starterBenchMax=Math.max(0,...starterBenchRows.flatMap(row=>[row.actual,row.bench]));
new Chart(document.getElementById('starterBenchPointsChart'),{type:'bar',data:{labels:D.teams.map(teamAbbrev),datasets:[{label:'Starter points',data:starterBenchRows.map(row=>row.actual),backgroundColor:'#4da3ff'},{label:'Bench points',data:starterBenchRows.map(row=>row.bench),backgroundColor:'#f5a623'}]},options:{maintainAspectRatio:false,plugins:{legend:{position:'bottom'},tooltip:{callbacks:{title:items=>items.length?D.teams[items[0].dataIndex]:''}}},scales:{x:{},y:{beginAtZero:true,max:starterBenchMax?starterBenchMax*1.08:1,title:{display:true,text:'Fantasy points'}}}}});
const differentialChart=new Chart(document.getElementById('differentialChart'),{type:'bar',data:{labels:[],datasets:[{label:'Points scored - points allowed',data:[],backgroundColor:[],borderRadius:4},{type:'line',label:'0 points',data:[],borderColor:'#a7b3c2',borderDash:[6,5],borderWidth:1.5,pointRadius:0,fill:false}]},options:{maintainAspectRatio:false,plugins:{title:{display:true,text:''},legend:{position:'bottom'}},scales:{x:{title:{display:true,text:'Week'}},y:{title:{display:true,text:'Point differential'},ticks:{precision:1}}}}});
function showDifferential(team){const rows=D.weekly_results[team]||[],values=rows.map(r=>r.point_diff),bound=Math.max(1,...values.map(v=>Math.abs(v)));differentialChart.options.plugins.title.text='Win/Loss Differential by week - '+teamAbbrev(team);const valueAxis=differentialChart.options.scales[differentialChart.options.indexAxis==='y'?'x':'y'];valueAxis.min=-bound;valueAxis.max=bound;differentialChart.data.labels=rows.map(r=>'W'+r.week);differentialChart.data.datasets[0].data=values;differentialChart.data.datasets[0].backgroundColor=rows.map(r=>r.outcome==='W'?'#3fb950':r.outcome==='L'?'#f85149':'#a7b3c2');differentialChart.data.datasets[1].data=values.map(()=>0);differentialChart.update();}
const differentialButtons=fillTeamButtons('differentialTeams',showDifferential);
const rosterStatsTable=document.getElementById('rosterStatsTable');
const allRosterPlayers=D.teams.flatMap(team=>D.rosters?.[D.roster_team_ids?.[team]]||[]);
const maxProjectionPpg=Math.max(1,...allRosterPlayers.map(player=>Math.abs(Number(player.points_vs_projection_ppg)||0)));
function projectionPpgColor(value){const normalized=Math.max(-1,Math.min(1,Number(value||0)/maxProjectionPpg));return `hsl(${60+60*normalized},88%,58%)`;}
const rosterSdBackdrop=document.createElement('div');rosterSdBackdrop.className='sd-backdrop';rosterSdBackdrop.setAttribute('aria-hidden','true');
const rosterSdPopover=document.createElement('div');rosterSdPopover.className='sd-popover';rosterSdPopover.setAttribute('role','dialog');rosterSdPopover.setAttribute('aria-labelledby','rosterSdTitle');rosterSdPopover.setAttribute('aria-hidden','true');
const rosterSdTitle=document.createElement('h3'),rosterSdSummary=document.createElement('div'),rosterSdChartBox=document.createElement('div'),rosterSdHeader=document.createElement('div'),rosterSdClose=document.createElement('button');
rosterSdTitle.id='rosterSdTitle';rosterSdHeader.className='sd-popover-header';rosterSdClose.id='rosterSdClose';rosterSdClose.className='sd-close';rosterSdClose.type='button';rosterSdClose.textContent='Close';rosterSdClose.setAttribute('aria-label','Close weekly scoring distribution');rosterSdHeader.append(rosterSdTitle,rosterSdClose);
rosterSdSummary.className='sd-summary';rosterSdChartBox.className='sd-chartbox';const rosterSdCanvas=document.createElement('canvas');rosterSdCanvas.id='rosterSdChart';rosterSdChartBox.append(rosterSdCanvas);rosterSdPopover.append(rosterSdHeader,rosterSdSummary,rosterSdChartBox);document.body.append(rosterSdBackdrop,rosterSdPopover);
let rosterSdChart=null,rosterSdHideTimer=null,rosterSdPinned=false,rosterSdAnchor=null,rosterSdReturningFocus=false;
function hideRosterDistribution(){clearTimeout(rosterSdHideTimer);const anchor=rosterSdPinned?rosterSdAnchor:null;rosterSdPinned=false;rosterSdPopover.classList.remove('active');rosterSdPopover.setAttribute('aria-hidden','true');rosterSdPopover.removeAttribute('aria-modal');rosterSdBackdrop.classList.remove('active');document.body.classList.remove('sd-modal-open');if(rosterSdChart){rosterSdChart.destroy();rosterSdChart=null;}if(anchor?.isConnected){rosterSdReturningFocus=true;anchor.focus({preventScroll:true});rosterSdReturningFocus=false;}}
function scheduleHideRosterDistribution(){clearTimeout(rosterSdHideTimer);if(!rosterSdPinned)rosterSdHideTimer=setTimeout(hideRosterDistribution,180);}
function positionRosterDistribution(){if(!rosterSdAnchor)return;const rect=rosterSdAnchor.getBoundingClientRect(),boxWidth=rosterSdPopover.offsetWidth,boxHeight=rosterSdPopover.offsetHeight,left=Math.max(12,Math.min(window.innerWidth-boxWidth-12,rect.left)),top=rect.bottom+8+boxHeight<window.innerHeight?rect.bottom+8:Math.max(12,rect.top-boxHeight-8);rosterSdPopover.style.left=`${left}px`;rosterSdPopover.style.top=`${top}px`;}
function showRosterDistribution(player,anchor,pin=false){
 if(rosterSdReturningFocus||(rosterSdPinned&&!pin))return;rosterSdAnchor=anchor;if(pin){rosterSdPinned=true;rosterSdPopover.setAttribute('aria-modal','true');rosterSdBackdrop.classList.add('active');document.body.classList.add('sd-modal-open');}
 clearTimeout(rosterSdHideTimer);const points=(player.weekly_scores||[]).map(row=>({week:Number(row.week),score:Number(row.score),projected:row.projected==null?null:Number(row.projected)})).filter(row=>Number.isFinite(row.score));
 const scores=points.map(row=>row.score),projectionSd=player.projection_sd==null?null:Number(player.projection_sd),projection=player.current_projection==null?null:Number(player.current_projection),projectionWeek=player.current_projection_week,model=player.projection_model||null;
 const modelMean=model&&projection!=null?projection*Number(model.mean_ratio):null,modelSd=model&&projection!=null?projection*Number(model.sd_ratio):null,logMean=model?Number(model.log_mean):null,logSd=model?Number(model.log_sd):null,positiveProbability=model?Number(model.positive_probability):0;
 rosterSdTitle.textContent=player.name+' · Weekly scores';
 const modelText=model&&projection!=null?`${model.source||'Lognormal fit'} · projection-scaled mean ${modelMean.toFixed(2)} pts · SD ${modelSd.toFixed(2)} pts · ${(100*positiveProbability).toFixed(0)}% positive component`:'Lognormal fit unavailable (needs historical ESPN projection data and a player or position fit)';
 const projectionText=projection==null?'No ESPN projection available':`Projected ${projection.toFixed(2)} pts${projectionWeek==null?'':` (W${projectionWeek})`}`;
 const residualText=projectionSd==null?'Projection error SD unavailable':`Projection error SD ${projectionSd.toFixed(2)} pts across ${Number(player.projection_games||0)} week(s)`;
 rosterSdSummary.textContent=`${scores.length} completed scoring week(s) · ${modelText} · ${projectionText} · ${residualText}. Fit uses positive weekly score/ESPN-projection ratios; zero and negative weeks remain as observed outcomes.`;
 if(rosterSdChart){rosterSdChart.destroy();rosterSdChart=null;}
 if(!points.length){rosterSdChartBox.replaceChildren();const empty=document.createElement('div');empty.className='sd-empty';empty.textContent='No completed weekly scores are available for this player.';rosterSdChartBox.append(empty);}
 else{
  if(!rosterSdCanvas.isConnected){rosterSdChartBox.replaceChildren(rosterSdCanvas);}
  const xMin=Math.min(0,...scores),xMax=Math.max(50,...scores);
  const datasets=[],curve=[];
  if(model&&projection!=null&&projection>0&&logSd>1e-6){for(let step=0;step<=100;step++){const x=xMin+(xMax-xMin)*step/100;if(x<=0)continue;const z=(Math.log(x/projection)-logMean)/logSd;curve.push({x,y:positiveProbability*Math.exp(-.5*z*z)/(x*logSd*Math.sqrt(2*Math.PI))});}if(curve.length)datasets.push({type:'line',label:'Lognormal fit · positive score/projection ratios',hideFromLegend:true,data:curve,borderColor:'#4da3ff',borderWidth:2.5,pointRadius:0,tension:.12,fill:false});}
  const peakDensity=curve.length?Math.max(...curve.map(point=>point.y)):0,markerTop=Math.max(peakDensity*1.08,.05),dotHeight=Math.max(peakDensity*.025,.004);
  datasets.push({type:'scatter',label:'Weekly scores',data:points.map((row,index)=>({x:row.score,y:dotHeight*(1+(index%3)*.35),week:row.week,projected:row.projected})),backgroundColor:'#f5a623',borderColor:'#161d26',borderWidth:1,pointRadius:5,pointHoverRadius:7});
  const marker=(label,value,color,dash)=>{if(value==null||!Number.isFinite(value))return;datasets.push({type:'line',label,data:[{x:value,y:0},{x:value,y:markerTop}],borderColor:color,borderDash:dash||[],borderWidth:1.5,pointRadius:0,fill:false});};
  marker('Model mean',modelMean,'#e6edf3',[5,4]);
  marker('ESPN projection',projection,'#f5a623',[2,3]);
  rosterSdChart=new Chart(rosterSdCanvas,{type:'scatter',data:{datasets},options:{responsive:true,maintainAspectRatio:false,animation:false,plugins:{legend:{display:true,position:'bottom',labels:{color:'#8b98a5',boxWidth:14,font:{size:10},filter:(item,data)=>!data.datasets[item.datasetIndex]?.hideFromLegend}},tooltip:{callbacks:{title:items=>{const raw=items[0]?.raw;if(raw?.week!=null)return `Week ${raw.week} · ${Number(raw.x).toFixed(2)} pts`;return items[0]?.dataset?.label||'';},label:item=>item.dataset.label==='Weekly scores'&&item.raw.projected!=null?`Actual ${Number(item.raw.x).toFixed(2)} pts · ESPN projection ${Number(item.raw.projected).toFixed(2)} pts · ratio ${item.raw.projected>0?(Number(item.raw.x)/Number(item.raw.projected)).toFixed(2):'—'}`:item.dataset.label}}},scales:{x:{type:'linear',min:xMin,max:xMax,title:{display:true,text:'Fantasy points'},grid:{color:'rgba(139,152,165,.15)'}},y:{beginAtZero:true,title:{display:true,text:curve.length?'Lognormal density':'Weekly scores'},grid:{color:'rgba(139,152,165,.15)'},ticks:{maxTicksLimit:4}}}}});
 }
 rosterSdPopover.classList.add('active');rosterSdPopover.setAttribute('aria-hidden','false');positionRosterDistribution();if(rosterSdChart)requestAnimationFrame(()=>rosterSdChart?.resize());if(pin)rosterSdClose.focus({preventScroll:true});
}
rosterSdClose.addEventListener('click',hideRosterDistribution);rosterSdBackdrop.addEventListener('click',hideRosterDistribution);
rosterSdPopover.addEventListener('mouseenter',()=>clearTimeout(rosterSdHideTimer));rosterSdPopover.addEventListener('mouseleave',scheduleHideRosterDistribution);
rosterSdPopover.addEventListener('focusin',()=>clearTimeout(rosterSdHideTimer));rosterSdPopover.addEventListener('focusout',event=>{if(!rosterSdPopover.contains(event.relatedTarget))scheduleHideRosterDistribution();});
document.addEventListener('keydown',event=>{if(!rosterSdPopover.classList.contains('active'))return;if(event.key==='Escape'){event.preventDefault();hideRosterDistribution();}else if(event.key==='Tab'&&rosterSdPinned){const controls=[...rosterSdPopover.querySelectorAll('button,[href],input,select,textarea,[tabindex]:not([tabindex="-1"])')].filter(control=>!control.disabled&&control.getClientRects().length),first=controls[0]||rosterSdClose,last=controls.at(-1)||first,inside=rosterSdPopover.contains(document.activeElement);if(event.shiftKey&&(!inside||document.activeElement===first)){event.preventDefault();last.focus();}else if(!event.shiftKey&&(!inside||document.activeElement===last)){event.preventDefault();first.focus();}}});
document.addEventListener('focusin',event=>{if(rosterSdPinned&&!rosterSdPopover.contains(event.target))rosterSdClose.focus({preventScroll:true});});
window.addEventListener('resize',()=>{if(rosterSdPopover.classList.contains('active')){positionRosterDistribution();rosterSdChart?.resize();}});

function renderRosterStats(team){
  hideRosterDistribution();
  const teamId=D.roster_team_ids?.[team],players=D.rosters?.[teamId]||[];
  rosterStatsTable.className='roster-table';rosterStatsTable.replaceChildren();
   const caption=document.createElement('caption');caption.className='muted';caption.style.textAlign='left';caption.style.padding='0 8px 8px';caption.textContent='Season averages and SD use each player’s completed scoring weeks across all fantasy teams, excluding NFL bye weeks. SD vs. Projections is modelled from positive actual/ESPN-projection ratios with zero and negative outcomes retained as discrete history. Hover or focus SD vs. Projections to see the lognormal fit, yellow weekly-score dots, ESPN projection, and model mean. The points axis spans 0–50 and expands only for observed scores outside that range.';rosterStatsTable.append(caption);
  const header=document.createElement('tr');
   const columns=[['Player','Player name or NFL team logo'],['Slot','Current lineup slot; BE and IR rows are bench/nonstarters'],['Position','Player position'],['PPG','Season points per game across all league-owned weeks, excluding bye weeks'],['Δ̅ vs. Projections (PPG)','Average signed actual points minus initial projection per played week'],['SD vs. Projections','Modelled SD of weekly actual-minus-ESPN-projection points using projection-scaled lognormal ratios; hover or focus to explore'],['Pos. Rank','ESPN position rank'],['Acquisition','How the player joined this roster and acquisition week when known'],['NFL Team','Player’s NFL team'],['Bye','NFL bye week']];
  columns.forEach(([label,title])=>{const th=document.createElement('th');setTableHeading(th,label);th.title=title;header.append(th);});rosterStatsTable.append(header);
   if(!players.length){const row=document.createElement('tr'),cell=document.createElement('td');cell.colSpan=columns.length;cell.className='roster-empty';cell.textContent='No roster data was returned for this team.';row.append(cell);rosterStatsTable.append(row);return;}
  let hasStarter=false,dividerAdded=false;
  players.forEach(player=>{
    const slot=player.slot||'BE',isNonstarter=slot==='BE'||slot==='IR';
    if(!isNonstarter)hasStarter=true;
    const row=document.createElement('tr');if(isNonstarter)row.classList.add('roster-bench');
    if(isNonstarter&&hasStarter&&!dividerAdded){row.classList.add('roster-bench-start');dividerAdded=true;}
    const playerCell=document.createElement('td'),playerDisplay=document.createElement('div');playerDisplay.className='roster-player-cell';
     const isDefense=['D/ST','DST','DEF'].includes(String(player.position||'').toUpperCase());const image=document.createElement('img');image.className='roster-photo'+(isDefense?' defense-logo':'');image.alt=isDefense?(player.nfl_team||'NFL defense'):player.name;image.loading='lazy';
     image.src=(isDefense?player.team_logo_url:player.photo_url)||'';image.onerror=()=>{const initials=document.createElement('span');initials.className='roster-photo roster-avatar-fallback';initials.textContent=String(isDefense?player.nfl_team:player.name||'?').split(/\s+/).map(part=>part[0]||'').join('').slice(0,2).toUpperCase();playerDisplay.replaceChild(initials,image);};
    const playerName=document.createElement('span');playerName.className='roster-player-name';playerName.textContent=player.name;if(player.injury_status&&!['ACTIVE','NORMAL','HEALTHY','[]'].includes(player.injury_status)){const injury=document.createElement('small');injury.className='player-injury';injury.textContent=' '+player.injury_status;playerName.append(injury);}playerDisplay.append(image,playerName);playerCell.append(playerDisplay);row.append(playerCell);
     const values=[slot,player.position||'—',`${Number(player.ppg||0).toFixed(2)}`,player.points_vs_projection_ppg==null?'—':`${Number(player.points_vs_projection_ppg)>=0?'+':''}${Number(player.points_vs_projection_ppg).toFixed(2)}`,player.projection_sd==null?'—':`${Number(player.projection_sd).toFixed(2)} pts`,player.pos_rank==null?'—':player.pos_rank];
     values.forEach((value,index)=>{const cell=document.createElement('td');if(index===0)cell.className='roster-slot';if(index===3&&player.points_vs_projection_ppg!=null){cell.style.color=projectionPpgColor(player.points_vs_projection_ppg);cell.style.fontWeight='750';}if(index===4){const trigger=document.createElement('button');trigger.type='button';trigger.className='sd-trigger';trigger.textContent=value;trigger.setAttribute('aria-label',`${player.name}: SD vs. Projections ${value}; show weekly scoring distribution`);trigger.title=`Modelled SD vs. Projections from ${Number(player.projection_games||0)} projected week(s). Hover, focus, or click to inspect the lognormal fit.`;trigger.addEventListener('mouseenter',()=>{if(window.matchMedia('(hover: hover)').matches)showRosterDistribution(player,trigger);});trigger.addEventListener('mouseleave',scheduleHideRosterDistribution);trigger.addEventListener('focus',()=>{if(window.matchMedia('(hover: hover)').matches)showRosterDistribution(player,trigger);});trigger.addEventListener('blur',scheduleHideRosterDistribution);trigger.addEventListener('click',()=>showRosterDistribution(player,trigger,true));cell.append(trigger);}else{cell.textContent=value;}row.append(cell);});
    const acquisitionCell=document.createElement('td'),acquisition=document.createElement('span');acquisition.textContent=player.acquisition==='Traded'?'Traded for':player.acquisition==='Waivers'?'Acquired':(player.acquisition||'—');acquisitionCell.append(acquisition);if(player.acquisition&&player.acquisition!=='Drafted'&&player.acquisition_week!=null){const week=document.createElement('span');week.className='acquisition-week';week.textContent=` (W${player.acquisition_week})`;acquisitionCell.append(week);}acquisitionCell.title=player.acquisition_week==null?'':`Joined this roster in Week ${player.acquisition_week}`;row.append(acquisitionCell);
    const nflCell=document.createElement('td');nflCell.textContent=player.nfl_team||'—';row.append(nflCell);
    const byeCell=document.createElement('td');byeCell.textContent=player.bye_week==null?'—':player.bye_week;if(Number(player.bye_week)===Number(D.current_week)){byeCell.style.color='#f85149';byeCell.style.fontWeight='800';byeCell.title='Bye week is this week';}row.append(byeCell);
    rosterStatsTable.append(row);
  });
}
const rosterButtons=fillTeamButtons('rosterTeams',renderRosterStats);
const winDiffTotals=D.teams.map(team=>{const rows=(D.weekly_results[team]||[]).filter(row=>row.outcome==='W');return rows.length?rows.reduce((sum,row)=>sum+Math.abs(Number(row.point_diff)||0),0)/rows.length:0;});
const lossDiffTotals=D.teams.map(team=>{const rows=(D.weekly_results[team]||[]).filter(row=>row.outcome==='L');return rows.length?-rows.reduce((sum,row)=>sum+Math.abs(Number(row.point_diff)||0),0)/rows.length:0;});
const overallDiffBound=Math.max(1,...winDiffTotals.map(Math.abs),...lossDiffTotals.map(Math.abs));
new Chart(document.getElementById('overallDifferentialChart'),{type:'bar',data:{labels:D.teams.map(teamAbbrev),datasets:[{label:'Point differential in wins',data:winDiffTotals,backgroundColor:'#3fb950',borderRadius:3,stack:'differential'},{label:'Point differential in losses',data:lossDiffTotals,backgroundColor:'#f85149',borderRadius:3,stack:'differential'},{type:'line',label:'0 points',data:D.teams.map(()=>0),borderColor:'#a7b3c2',borderDash:[6,5],borderWidth:1.5,pointRadius:0,fill:false}]},options:{maintainAspectRatio:false,plugins:{legend:{position:'bottom'},tooltip:{callbacks:{title:items=>items.length?D.teams[items[0].dataIndex]:''}}},scales:{x:{stacked:true,ticks:{maxRotation:45,minRotation:0}},y:{stacked:true,min:-overallDiffBound,max:overallDiffBound,title:{display:true,text:'Point differential'},ticks:{precision:0}}}}});

const standingsTable=document.getElementById('standingsTable');
function appendTableHeader(table,labels){const tr=document.createElement('tr');labels.forEach(label=>{const th=document.createElement('th');setTableHeading(th,label);tr.append(th);});table.append(tr);}
function colorByLeagueAverage(value,values){const avg=values.reduce((sum,v)=>sum+v,0)/(values.length||1),lo=Math.min(...values,avg),hi=Math.max(...values,avg),red=[248,81,73],yellow=[245,214,108],green=[63,185,80];let a,b,t;if(value<=avg){a=red;b=yellow;t=avg===lo?1:(value-lo)/(avg-lo);}else{a=yellow;b=green;t=hi===avg?1:(value-avg)/(hi-avg);}t=Math.max(0,Math.min(1,t));return 'rgb('+a.map((channel,i)=>Math.round(channel+(b[i]-channel)*t)).join(',')+')';}
const playoffOrder=[...(D.playoff_teams||[]),...(D.consolation_teams||[])],playoffPositionByTeam=new Map(playoffOrder.map(row=>[row.team,Number(row.seed)]));
const sortKeys={position:'playoff_position',team:'team',wins:'wins',losses:'losses',ties:'ties',pct:'pct',last3:'last3_pct',games_back:'games_back',points_for:'points_for',points_against:'points_against',point_diff:'point_diff'};
const sortLabels={position:'Position',team:'Team',wins:'W',losses:'L',ties:'T',pct:'PCT',last3:'Last 3',games_back:'GB',points_for:'PF (PPG)',points_against:'PA (PPG)',point_diff:'DIFF'};
const defaultSortDirection={position:1,team:1,wins:-1,losses:1,ties:-1,pct:-1,last3:-1,games_back:1,points_for:-1,points_against:1,point_diff:-1};let standingsSort='position',standingsDirection=1;
function renderStandings(){
  const key=sortKeys[standingsSort]||'playoff_position',direction=standingsDirection;
  const positionOf=row=>Number(row.playoff_position??playoffPositionByTeam.get(row.team)??row.espn_rank??999);
  const rows=[...D.standings].sort((a,b)=>standingsSort==='team'?direction*String(a.team||'').localeCompare(String(b.team||'')):direction*(Number(standingsSort==='position'?positionOf(a):a[key]||0)-Number(standingsSort==='position'?positionOf(b):b[key]||0))||positionOf(a)-positionOf(b));
  standingsTable.replaceChildren();const header=document.createElement('tr');
  Object.entries(sortLabels).forEach(([key,label])=>{const th=document.createElement('th');setTableHeading(th,label+(key===standingsSort?(direction<0?' ▼':' ▲'):''));th.className='sortable';th.setAttribute('aria-sort',key===standingsSort?(direction<0?'descending':'ascending'):'none');th.title='Sort by '+label;th.addEventListener('click',()=>{if(standingsSort===key)standingsDirection*=-1;else{standingsSort=key;standingsDirection=defaultSortDirection[key];}renderStandings();});header.append(th);});standingsTable.append(header);
  const playoffCount=Number(D.playoff_team_count||D.playoff_teams?.length||0);
   rows.forEach((row,index)=>{const playoffBoundary=standingsDirection>0?playoffCount-1:rows.length-playoffCount-1;const tr=document.createElement('tr');if(standingsSort==='position'&&playoffCount>0&&playoffCount<rows.length&&index===playoffBoundary)tr.classList.add('playoff-cut');const position=document.createElement('td');position.textContent=positionOf(row);tr.append(position);const team=document.createElement('td');team.className='standings-team';const markers=row.clinching||[];const teamName=document.createElement('span');teamName.className='standings-full-name';teamName.textContent=row.team;team.append(teamName);const abbrev=document.createElement('span');abbrev.className='standings-abbrev';abbrev.textContent=teamAbbrev(row.team);team.append(abbrev);if(markers.length){const tags=document.createElement('span');tags.className='clinching-tags';tags.textContent=' '+markers.join(' ');tags.title=markers.map(mark=>({x:'Clinched playoff berth',y:'Clinched division',z:'Clinched first-round bye',e:'Eliminated'}[mark]||mark)).join(' · ');team.append(tags);}team.title=row.team+(markers.length?' · '+markers.map(mark=>({x:'Clinched playoff berth',y:'Clinched division',z:'Clinched first-round bye',e:'Eliminated'}[mark]||mark)).join(' · '):'');team.setAttribute('aria-label',team.title);tr.append(team);const values=[row.wins,row.losses,row.ties,Number(row.pct||0).toFixed(3),`${row.last3_wins||0}-${row.last3_losses||0}-${row.last3_ties||0}`,row.games_back===0?'—':Number(row.games_back||0).toFixed(1)];values.forEach(value=>{const td=document.createElement('td');td.textContent=value;tr.append(td);});
    const games=Number(row.games||0),pf=Number(row.points_for||0),pa=Number(row.points_against||0),diff=Number(row.point_diff||0);
    [[pf,'points_for',false],[pa,'points_against',true],[diff,'point_diff',false]].forEach(([value,metric,invert])=>{const td=document.createElement('td');td.className='standings-value';setTableCellText(td,metric==='point_diff'?value.toFixed(1):`${value.toFixed(1)} (${games?(value/games).toFixed(1):'0.0'} PPG)`);const values=D.standings.map(r=>Number(r[metric]||0));td.style.color=colorByLeagueAverage(invert?-value:value,invert?values.map(v=>-v):values);tr.append(td);});
    standingsTable.append(tr);
  });
}
renderStandings();

const leaderboardWinnerHost=document.getElementById('leaderboardWinners'),leaderboardLastHost=document.getElementById('leaderboardLast'),seasonLookup=new Map((D.season||[]).map(row=>[row.team,row])),tradeLookup=new Map((D.trade_ratings||[]).map(row=>[row.team,row]));
const leaderboardCategories=[
  {title:'Highest Scoring',last:'Anemic',icon:'🏆',value:team=>Number(D.standings.find(row=>row.team===team)?.points_for||0),metric:v=>`${v.toFixed(1)} points scored`,best:'max',accent:'#f5c451'},
  {title:'Luckiest',last:'Hated by God',icon:'🍀',value:team=>Number(seasonLookup.get(team)?.luck||0),metric:v=>`${v>=0?'+':''}${v.toFixed(2)} schedule luck`,best:'max',accent:'#58d68d'},
  {title:'COTY',last:'Loser of Men',icon:'🧠',value:team=>Number(D.starter_bench_totals?.[team]?.left_ppg||0),metric:v=>`${v.toFixed(2)} PPG left on the bench`,best:'min',accent:'#65b8ff'},
  {title:'GM of the Year',last:'Fleeced 24/7',icon:'🤝',value:team=>Number(tradeLookup.get(team)?.score||0),metric:v=>`${v>=0?'+':''}${v.toFixed(2)} trade points/week`,best:'max',accent:'#d58bff'},
];
function drawLeaderboardBadge(host,category,result,label,icon,accent){const badge=document.createElement('div');badge.className='leaderboard-badge';badge.style.setProperty('--accent',accent);badge.title=result.team;const iconNode=document.createElement('div');iconNode.className='icon';iconNode.textContent=icon;const titleNode=document.createElement('div');titleNode.className='title';titleNode.textContent=label;const teamNode=document.createElement('div');teamNode.className='team';teamNode.textContent=teamAbbrev(result.team);const metricNode=document.createElement('div');metricNode.className='metric';metricNode.textContent=category.metric(result.value);badge.append(iconNode,titleNode,teamNode,metricNode);host.append(badge);}
leaderboardCategories.forEach(category=>{const ranked=D.teams.map(team=>({team,value:category.value(team)}));ranked.sort((a,b)=>(category.best==='min'?a.value-b.value:b.value-a.value)||D.teams.indexOf(a.team)-D.teams.indexOf(b.team));drawLeaderboardBadge(leaderboardWinnerHost,category,ranked[0],category.title,category.icon,category.accent);drawLeaderboardBadge(leaderboardLastHost,category,ranked[ranked.length-1],category.last,'💩','#f06a6a');});

const powerTable=document.getElementById('powerTable'),powerWeeksHost=document.getElementById('powerWeeks'),powerColors=D.teams.map((_,i)=>`hsl(${Math.round(360*i/Math.max(1,D.teams.length))} 78% 58%)`);appendTableHeader(powerTable,['Rank','Team','Score']);
function renderPowerRankings(rows){powerTable.replaceChildren();appendTableHeader(powerTable,['Rank','Team','Score']);const scores=rows.map(row=>row.score);rows.forEach(row=>{const tr=document.createElement('tr');[row.rank,teamAbbrev(row.team),row.score.toFixed(1)].forEach((value,index)=>{const td=document.createElement('td');td.textContent=value;if(index===2){td.className='standings-value';td.style.color=colorByLeagueAverage(row.score,scores);}if(index===1){td.title=row.team;const dot=document.createElement('span');dot.className='power-team-dot';dot.style.backgroundColor=powerColors[D.teams.indexOf(row.team)];dot.title=row.team+' line color';dot.setAttribute('aria-label',row.team+' line color');dot.style.marginRight='8px';td.prepend(dot);}tr.append(td);});powerTable.append(tr);});}
const powerHistory=D.power_history||[];const powerChoices=[...powerHistory,{week:'Current',teams:D.power_rankings}];
powerChoices.forEach((entry,index)=>makeChoiceButton(powerWeeksHost,entry.week==='Current'?'Current':'W'+entry.week,'Power rankings after week '+entry.week,index===powerChoices.length-1,()=>{[...powerWeeksHost.children].forEach((button,i)=>{const active=i===index;button.classList.toggle('active',active);button.setAttribute('aria-pressed',String(active));});renderPowerRankings(entry.teams);}));renderPowerRankings(D.power_rankings);
const powerHighlight=document.getElementById('powerHighlight');let pinnedPowerTeam=null;
const powerEndLabels={id:'powerEndLabels',afterDatasetsDraw(chart){if(chart.canvas.id!=='powerHistoryChart'||!chart.chartArea||!chart.data.labels.length)return;const ctx=chart.ctx,area=chart.chartArea,scale=chart.scales.y;const labels=chart.data.datasets.map((dataset,index)=>{let pointIndex=dataset.data.length-1;while(pointIndex>=0&&(dataset.data[pointIndex]==null||!Number.isFinite(Number(dataset.data[pointIndex]))))pointIndex--;return pointIndex<0?null:{index,y:scale.getPixelForValue(Number(dataset.data[pointIndex])),text:teamAbbrev(D.teams[index])};}).filter(Boolean).sort((a,b)=>a.y-b.y);const low=area.top+5,high=area.bottom-4,gap=labels.length>1?Math.min(10,(high-low)/(labels.length-1)):10,fontSize=Math.max(6,Math.min(9,gap-1));labels.forEach((label,index)=>{label.y=Math.max(low,label.y);if(index)label.y=Math.max(label.y,labels[index-1].y+gap);});for(let i=labels.length-1;i>=0;i--)labels[i].y=Math.min(labels[i].y,high-(labels.length-1-i)*gap);ctx.save();ctx.font=`600 ${fontSize}px system-ui,Segoe UI,Arial,sans-serif`;ctx.textAlign='left';ctx.textBaseline='middle';labels.forEach(label=>{ctx.fillStyle=powerColors[label.index];ctx.fillText(label.text,area.right+5,label.y);});ctx.restore();}};Chart.register(powerEndLabels);
const powerChart=new Chart(document.getElementById('powerHistoryChart'),{type:'line',data:{labels:powerHistory.map(row=>'W'+row.week),datasets:D.teams.map((team,index)=>({label:team,data:powerHistory.map(week=>week.teams.find(row=>row.team===team)?.rank??null),borderColor:powerColors[index],backgroundColor:powerColors[index],borderWidth:1.5,pointRadius:1,pointHoverRadius:5,tension:.18,spanGaps:false}))},options:{maintainAspectRatio:false,layout:{padding:{right:36}},interaction:{mode:'nearest',intersect:false},plugins:{legend:{display:false},tooltip:{callbacks:{title:items=>items.length?'Week '+powerHistory[items[0].dataIndex]?.week:'',label:item=>`${D.teams[item.datasetIndex]} · rank ${item.raw}`}}},scales:{y:{reverse:true,min:1,max:D.teams.length,ticks:{stepSize:1},title:{display:true,text:'Power rank (1 is best)'}},x:{title:{display:true,text:'Completed week'}}},onHover:(event,elements)=>{if(pinnedPowerTeam===null)highlightPowerTeam(elements[0]?.datasetIndex??null);},onClick:(event,elements)=>{const index=elements[0]?.datasetIndex;if(index===undefined){pinnedPowerTeam=null;highlightPowerTeam(null);}else{pinnedPowerTeam=pinnedPowerTeam===index?null:index;highlightPowerTeam(pinnedPowerTeam);}}}});
function highlightPowerTeam(index){powerChart.data.datasets.forEach((dataset,i)=>{dataset.borderColor=index===null?powerColors[i]:(i===index?powerColors[i]:'rgba(160,170,180,.18)');dataset.backgroundColor=dataset.borderColor;dataset.borderWidth=index===i?4:1.5;dataset.pointRadius=index===i?2:0;});powerHighlight.textContent=index===null?'Hover over or click a line to highlight a team.':D.teams[index];powerHighlight.style.color=index===null?'var(--muted)':powerColors[index];powerChart.update('none');}
 const playoffBracket=document.getElementById('playoffBracket'),consolationBracket=document.getElementById('consolationBracket'),playoffNote=document.getElementById('playoffBracketNote'),consolationHeading=document.getElementById('consolationBracketHeading');
function renderPlayoffBracket(){
  playoffBracket.replaceChildren();consolationBracket.replaceChildren();playoffBracket.classList.add('bracket');consolationBracket.classList.add('bracket');
  playoffNote.textContent=D.bracket_live_week?`Includes in-progress Week ${D.bracket_live_week} scores; refreshes with dashboard updates.`:'Based on current standings; refreshes with dashboard updates.';
  const entrants=[...(D.playoff_teams||[])].sort((a,b)=>Number(a.seed)-Number(b.seed));
  const consolation=[...(D.consolation_teams||[])].sort((a,b)=>Number(a.seed)-Number(b.seed));
  const roundInfo=D.playoff_rounds||[];
  const playoffTierType=String(D.playoff_tier_type||'').toUpperCase();
  const winnersConsolation=playoffTierType.includes('WINNERS_CONSOLATION_LADDER')||(entrants.length===4&&roundInfo.length>=2);
  if(!D.playoff_team_count||!entrants.length){const p=document.createElement('p');p.className='muted';p.textContent='ESPN does not report playoff teams for this league.';playoffBracket.append(p);}
  function roundHeading(index,label,status='TBD'){
    const h=document.createElement('h3'),info=roundInfo[index];h.textContent=`${status} | ${label}`;
    if(info){const date=document.createElement('span');date.className='bracket-date';const weeks=info.nfl_weeks||[];date.textContent=`NFL WEEK${weeks.length===1?'':'S'} ${weeks.join('–')}${info.date_range?` · ${info.date_range}`:''}`;h.append(date);}
    return h;
  }
  function teamLabel(team){return team?`#${team.seed} · ${teamAbbrev(team.team)} (${team.record})`:null;}
  function addColumn(host,index,label,matches,options={}){
    const col=document.createElement('div');col.className='bracket-round'+(options.final?' bracket-final':'');col.append(roundHeading(index,label,options.status||'TBD'));
    matches.forEach(match=>{
      if(match.sectionTitle)col.append(roundHeading(match.roundIndex??index,match.sectionTitle,match.status||'TBD'));
      const sides=Array.isArray(match)?match:(match.sides||[]),card=document.createElement('div');card.className='bracket-match';
      sides.forEach(sideLabel=>{const side=document.createElement('div');side.className='bracket-side'+(!sideLabel||/^(Winner|Loser) of/.test(sideLabel)||sideLabel==='BYE'?' muted':'');side.textContent=sideLabel||'TBD';card.append(side);});
      if(match.note){const note=document.createElement('div');note.className='bracket-note';note.textContent=match.note;card.append(note);}
      col.append(card);
    });
    host.append(col);
  }
  function buildSingleElimination(host,rows,isConsolation=false){
    if(rows.length<2){const p=document.createElement('p');p.className='muted';p.textContent='Not enough teams are available to draw this bracket.';host.append(p);return;}
    let size=1;while(size<rows.length)size*=2;
    let seedOrder=[1,2];for(let n=4;n<=size;n*=2)seedOrder=seedOrder.flatMap(seed=>[seed,n+1-seed]);
    const bySeed=new Map(rows.map((row,index)=>[Number(isConsolation?index+1:row.seed),teamLabel(row)]));let nodes=seedOrder.map(seed=>bySeed.get(seed)||null),roundIndex=0,gameNumber=1;
    while(nodes.length>1){
      const matches=[],next=[];
      for(let i=0;i<nodes.length;i+=2){
        const left=nodes[i],right=nodes[i+1],number=gameNumber++;
        // ESPN lists the lower seed above its higher-seeded opponent in Round 1.
        matches.push(roundIndex===0?[right||'BYE',left||'BYE']:[left||'BYE',right||'BYE']);
        next.push(left&&!right?left:right&&!left?right:`Winner of Game ${number}`);
      }
      const final=nodes.length===2,label=roundIndex===0?(size===4?'Round 1':'Playoff Round 1'):final?'Championship':`Round ${roundIndex+1}`;
      if(final&&winnersConsolation&&!isConsolation&&roundIndex===1){
        matches.push({sectionTitle:"Winner's Consolation Ladder",roundIndex,status:'TBD',sides:['Loser of Game 1','Loser of Game 2']});
      }
      addColumn(host,roundIndex,label,matches,{final,status:roundIndex===0?'Projected':'TBD'});nodes=next;roundIndex++;
    }
  }
  function renderConsolationLadder(host,rows){
    if(rows.length<2){const p=document.createElement('p');p.className='muted';p.textContent='Not enough teams are available to draw this ladder.';host.append(p);return;}
    if(rows.length%2){consolationHeading.textContent='Consolation Bracket';buildSingleElimination(host,rows,true);return;}
    consolationHeading.textContent='Consolation Ladder';
    const firstRoundCount=rows.length/2,firstRound=[],secondRound=[];
    for(let i=0;i<firstRoundCount;i++){
      const game=i+1;
      const note=firstRoundCount===1?`GmC${game} · Consolation placement`: `GmC${game} · W to GmC${i<2?firstRoundCount+1:firstRoundCount+i}, L to GmC${i===0?firstRoundCount+2:i>=firstRoundCount-2?rows.length:firstRoundCount+i+2}`;
      firstRound.push({sides:[teamLabel(rows[i*2+1])||'BYE',teamLabel(rows[i*2])||'BYE'],note});
    }
    if(firstRoundCount>1){
      secondRound.push({sides:['Winner of GmC1','Winner of GmC2'],note:`GmC${firstRoundCount+1}`});
      for(let game=2;game<firstRoundCount;game++)secondRound.push({sides:[`Loser of GmC${game-1}`,`Winner of GmC${game+1}`],note:`GmC${firstRoundCount+game}`});
      secondRound.push({sides:[`Loser of GmC${firstRoundCount-1}`,`Loser of GmC${firstRoundCount}`],note:`GmC${rows.length}`});
    }
    addColumn(host,0,'Round 1',firstRound,{status:'Projected'});
    if(secondRound.length)addColumn(host,1,'Round 2',secondRound,{status:'TBD'});
  }
  if(entrants.length)buildSingleElimination(playoffBracket,entrants);
  if(consolation.length){
    const ladder=playoffTierType.includes('CONSOLATION_LADDER')||consolation.length>=4&&consolation.length%2===0;
    if(ladder)renderConsolationLadder(consolationBracket,consolation);else{consolationHeading.textContent='Consolation Bracket';buildSingleElimination(consolationBracket,consolation,true);}
  }else{consolationHeading.textContent='Consolation Ladder';const p=document.createElement('p');p.className='muted';p.textContent='No consolation-round teams are available.';consolationBracket.append(p);}
}
renderPlayoffBracket();
function bindSubtabs(buttonSelector,viewSelector,prefix,key){document.querySelectorAll(buttonSelector).forEach(button=>button.addEventListener('click',()=>{document.querySelectorAll(buttonSelector).forEach(other=>{const active=other===button;other.classList.toggle('active',active);other.setAttribute('aria-selected',String(active));});document.querySelectorAll(viewSelector).forEach(view=>view.classList.toggle('active',view.id===prefix+button.dataset[key]));requestAnimationFrame(()=>document.querySelectorAll('.panel.active canvas').forEach(canvas=>Chart.getChart(canvas)?.resize()));}));}
bindSubtabs('.league-subtab','#panel-league .league-view','league-view-','leagueView');bindSubtabs('.team-subtab','#panel-team .team-view','team-view-','teamView');bindSubtabs('.luck-subtab','#panel-luck .luck-view','luck-view-','luckView');bindSubtabs('.trades-subtab','#panel-trades .trades-view','trades-view-','tradesView');

const luckData=new Map(D.season.map(r=>[r.team,r]));const luckLine=new Chart(document.getElementById('luckLine'),{type:'line',data:{labels:[],datasets:[{label:'Expected wins',data:[],borderColor:colors[0],borderWidth:3,pointRadius:3},{label:'Actual wins',data:[],borderColor:colors[1],borderWidth:3,pointRadius:3,fill:{target:'-1',above:'rgba(63,185,80,.25)',below:'rgba(248,81,73,.25)'}}]},options:{maintainAspectRatio:false,plugins:{title:{display:true,text:''}},interaction:{mode:'index',intersect:false},scales:{y:{beginAtZero:true,max:Math.max(1,Number(D.completed_week)||0),title:{display:true,text:'Cumulative wins (maximum possible = completed weeks)'}}}}});
function showLuck(team){const r=luckData.get(team);const weeks=r?.weeks||[];luckLine.options.plugins.title.text=teamAbbrev(team);luckLine.data.labels=['Start',...weeks.map(w=>'W'+w)];luckLine.data.datasets[0].data=[0,...(r?.cum_xw||[])];luckLine.data.datasets[1].data=[0,...(r?.cum_actual||[])];luckLine.update();document.getElementById('luckNote').textContent=r?`Actual ${r.actual.toFixed(1)} · Expected ${r.xw.toFixed(2)} · Luck ${r.luck>=0?'+':''}${r.luck.toFixed(2)} · Expected win rate ${(100*r.xwin_pct).toFixed(1)}%`:'';}const luckButtons=fillTeamButtons('luckTeams',showLuck);
new Chart(document.getElementById('luckBars'),{type:'bar',data:{labels:D.season.map(r=>teamAbbrev(r.team)),datasets:[{data:D.season.map(r=>r.luck),backgroundColor:D.season.map(r=>r.luck>=0?'#3fb950':'#f85149'),borderRadius:4}]},options:{maintainAspectRatio:false,indexAxis:'y',plugins:{legend:{display:false},tooltip:{callbacks:{title:items=>items.length?D.season[items[0].dataIndex]?.team:''}}},scales:{x:{title:{display:true,text:'Actual wins − expected wins'}}}}});
const qualityRows=(D.quality_rankings||[]).map(row=>({...row,opponent_ppg_wins_display:row.opponent_ppg_wins==null?'—':`${Number(row.opponent_ppg_wins).toFixed(1)} PPG`,opponent_ppg_losses_display:row.opponent_ppg_losses==null?'—':`${Number(row.opponent_ppg_losses).toFixed(1)} PPG`}));
renderSortableStatsTable('qualityTable',[{key:'team',label:'Team',render:row=>teamAbbrev(row.team)},{key:'opponent_ppg_wins',label:'Opponent PPG in wins',render:row=>row.opponent_ppg_wins_display},{key:'opponent_ppg_losses',label:'Opponent PPG in losses',render:row=>row.opponent_ppg_losses_display},{key:'win_quality',label:'Win quality'},{key:'loss_quality',label:'Loss quality'},{key:'rating',label:'Net quality'}],qualityRows);
const heat=document.getElementById('heat');const hr=document.createElement('tr');['Team',...Array.from({length:D.completed_week},(_,i)=>'W'+(i+1)),'xW','Actual','Luck'].forEach(x=>{const c=document.createElement('th');setTableHeading(c,x);hr.append(c)});heat.append(hr);D.teams.forEach(team=>{const tr=document.createElement('tr');const name=document.createElement('td');name.textContent=teamAbbrev(team);name.title=team;tr.append(name);(D.heat[team]||[]).forEach(v=>{const td=document.createElement('td');td.textContent=v==null?'—':v.toFixed(2);if(v!=null)td.style.background=`hsl(${120*v},65%,45%)`;tr.append(td)});const r=luckData.get(team)||{xw:0,actual:0,luck:0};[r.xw.toFixed(2),r.actual.toFixed(1),(r.luck>=0?'+':'')+r.luck.toFixed(2)].forEach(v=>{const td=document.createElement('td');td.textContent=v;tr.append(td)});heat.append(tr)});

let liveGameWindows=[],liveSamplingWindows=[],liveShadedSpans=[],liveTimestamps=[];const gameActivityPlugin={id:'gameActivity',beforeDatasetsDraw(chart){if(chart.canvas.id!=='liveChart'||!liveShadedSpans.length)return;const {ctx,chartArea,scales}=chart,xScale=scales.x;if(!chartArea||!xScale)return;ctx.save();ctx.fillStyle='rgba(77,163,255,.08)';for(const [start,end] of liveShadedSpans){const x1=xScale.getPixelForValue(start),x2=xScale.getPixelForValue(end),left=Math.max(chartArea.left,Math.min(x1,x2)),right=Math.min(chartArea.right,Math.max(x1,x2));if(right>=left)ctx.fillRect(left,chartArea.top,Math.max(1,right-left),chartArea.bottom-chartArea.top);}ctx.restore();}};Chart.register(gameActivityPlugin);
 let liveChart=new Chart(document.getElementById('liveChart'),{type:'line',data:{datasets:[{label:'Win probability',data:[],borderColor:colors[0],backgroundColor:colors[0],fill:{target:{value:50},above:'rgba(245,166,35,.28)',below:'rgba(77,163,255,.25)'},pointRadius:0,borderWidth:2.5,tension:.18},{label:'50%',data:[],borderColor:'#c9d4de',borderDash:[7,5],borderWidth:1.5,pointRadius:0,fill:false}]},options:{maintainAspectRatio:false,animation:false,plugins:{legend:{display:false},title:{display:false},tooltip:{filter:item=>item.datasetIndex===0,callbacks:{title:items=>{const index=Math.max(0,Math.min(liveTimestamps.length-1,Math.round(items[0]?.parsed.x||0)));return liveTimestamps.length?new Date(liveTimestamps[index]).toLocaleString([],{weekday:'short',month:'short',day:'numeric',hour:'numeric',minute:'2-digit'}):'';},label:item=>`${document.getElementById('liveTopTeam').textContent} win probability: ${Number(item.parsed.y).toFixed(1)}%`}}},interaction:{mode:'index',intersect:false},scales:{y:{min:0,max:100,title:{display:true,text:'Home team win probability (%)'}},x:{type:'linear',grid:{drawOnChartArea:false,drawTicks:false},ticks:{autoSkip:true,autoSkipPadding:14,maxTicksLimit:7,minRotation:0,maxRotation:0,callback:value=>{const index=Math.max(0,Math.min(liveTimestamps.length-1,Math.round(Number(value))));const date=liveTimestamps[index]?new Date(liveTimestamps[index]):null;return date?date.toLocaleString([],{weekday:'short',hour:'numeric'}):'';}}}}}});
 const multiverse=D.fantasy_multiverse||{},multiverseTeamsHost=document.getElementById('multiverseTeams'),multiverseColors=D.teams.map((_,i)=>`hsl(${Math.round(360*i/Math.max(D.teams.length,1))} 78% 58%)`),multiverseBins=Array.from({length:Math.max(1,(multiverse.weeks_used||[]).length+1)},(_,i)=>i),multiverseCounts=multiverse.distributions||{};
 const multiverseSummaryRows=D.teams.map(team=>{const actual=Number(multiverse.actual_wins?.[team]||0),counts=multiverseCounts[team]||[],total=Number(multiverse.simulations||counts.reduce((sum,row)=>sum+Number(row.count||0),0)),weighted=counts.reduce((sum,row)=>sum+Number(row.wins||0)*Number(row.count||0),0),atOrBelow=counts.reduce((sum,row)=>sum+(Number(row.wins||0)<=actual?Number(row.count||0):0),0);return{team,actual_wins:actual,average_wins:total?weighted/total:null,win_percentile:total?100*atOrBelow/total:null};});
function renderMultiverseSummary(){const table=document.getElementById('multiverseSummaryTable'),cols=[['team','Team'],['actual_wins','Actual wins'],['average_wins','Average wins'],['win_percentile','Wins percentile']];let key='win_percentile',direction=-1;const hueColor=(value,values)=>{if(value===null||value===undefined)return 'var(--muted)';const lo=Math.min(...values.filter(v=>v!=null)),hi=Math.max(...values.filter(v=>v!=null)),ratio=hi>lo?(value-lo)/(hi-lo):1;return `hsl(${120*Math.max(0,Math.min(1,ratio))},85%,58%)`;};function draw(){const ordered=[...multiverseSummaryRows].sort((a,b)=>{const av=a[key],bv=b[key];return (key==='team'?direction*String(av).localeCompare(String(bv)):direction*((av??-Infinity)-(bv??-Infinity)))||D.teams.indexOf(a.team)-D.teams.indexOf(b.team);});table.replaceChildren();const head=document.createElement('tr');cols.forEach(([column,label])=>{const th=document.createElement('th');setTableHeading(th,label+(column===key?(direction<0?' ▼':' ▲'):''));th.className='sortable';th.title='Sort by '+label;th.addEventListener('click',()=>{if(key===column)direction*=-1;else{key=column;direction=column==='team'?1:-1;}draw();});head.append(th);});table.append(head);const colorKeys=['win_percentile'],colorValues=Object.fromEntries(colorKeys.map(k=>[k,multiverseSummaryRows.map(row=>row[k])]));ordered.forEach(row=>{const tr=document.createElement('tr');cols.forEach(([column])=>{const td=document.createElement('td');if(column==='team'){td.textContent=teamAbbrev(row.team);td.title=row.team;}else{const value=row[column];td.textContent=value==null?'—':column==='win_percentile'?`${value.toFixed(1)}%`:value.toFixed(2);if(colorKeys.includes(column)){td.style.color=hueColor(value,colorValues[column]);td.style.fontWeight='700';}}tr.append(td);});table.append(tr);});}draw();}
 renderMultiverseSummary();
function multiverseProbability(team){const rows=multiverseCounts[team]||[],total=multiverse.simulations||1;return multiverseBins.map(wins=>{const item=rows.find(row=>row.wins===wins);return item?100*item.count/total:0;});}
const multiverseMarker={id:'multiverseActualMarker',afterDraw(chart){const actual=chart.$actualWins;if(actual===undefined||actual===null)return;const horizontal=chart.options.indexAxis==='y',pixel=chart.scales[horizontal?'y':'x'].getPixelForValue(actual);if(!Number.isFinite(pixel))return;const {ctx,chartArea}=chart;ctx.save();ctx.strokeStyle='#f5a623';ctx.lineWidth=2;ctx.setLineDash([7,5]);ctx.beginPath();ctx.moveTo(horizontal?chartArea.left:pixel,horizontal?pixel:chartArea.top);ctx.lineTo(horizontal?chartArea.right:pixel,horizontal?pixel:chartArea.bottom);ctx.stroke();ctx.setLineDash([]);ctx.fillStyle='#f5a623';ctx.font='12px system-ui';ctx.textAlign=horizontal?'right':'center';ctx.fillText('Actual: '+actual,horizontal?chartArea.right-4:pixel,horizontal?Math.max(chartArea.top+14,pixel-5):chartArea.top+14);ctx.restore();}};Chart.register(multiverseMarker);
let selectedMultiverseTeam=D.teams[0]||'',pinnedMultiverseIndex=null,multiverseFirstPie=null;
function highlightMultiversePie(team){if(!multiverseFirstPie)return;const dataset=multiverseFirstPie.data.datasets[0];dataset.offset=multiverseFirstPie.$teams.map(name=>name===team?14:0);dataset.borderWidth=multiverseFirstPie.$teams.map(name=>name===team?4:1);dataset.borderColor=multiverseFirstPie.$teams.map(name=>name===team?'#e6edf3':'#161d26');dataset.backgroundColor=multiverseFirstPie.$teams.map(name=>{const color=multiverseColors[D.teams.indexOf(name)];return name===team?color:color.replace(')', ' / .45)');});multiverseFirstPie.update();}
const multiverseTeamChart=new Chart(document.getElementById('multiverseTeamChart'),{type:'bar',data:{labels:multiverseBins.map(String),datasets:[{label:'Probability',data:[],backgroundColor:'rgba(77,163,255,.65)',borderColor:'#4da3ff',borderWidth:1}]},options:{maintainAspectRatio:false,plugins:{legend:{display:false},tooltip:{callbacks:{label:item=>item.raw.toFixed(2)+'% of simulated schedules'}}},scales:{x:{title:{display:true,text:'Wins'}},y:{beginAtZero:true,title:{display:true,text:'Schedule probability (%)'}}}}});
function showMultiverseTeam(team){selectedMultiverseTeam=team;highlightMultiversePie(team);const index=D.teams.indexOf(team),probabilities=multiverseProbability(team);multiverseTeamChart.data.datasets[0].data=probabilities;multiverseTeamChart.data.datasets[0].backgroundColor=`${multiverseColors[index]}`;multiverseTeamChart.data.datasets[0].borderColor=multiverseColors[index];multiverseTeamChart.$actualWins=multiverse.actual_wins?.[team]??null;multiverseTeamChart.options.plugins.title={display:true,text:teamAbbrev(team)+' · wins under simulated schedules'};multiverseTeamChart.update();document.getElementById('multiverseTeamLabel').textContent=`Real schedule: ${multiverse.actual_wins?.[team]??0} wins · ${multiverse.simulations||0} schedules`;
 [...multiverseTeamsHost.children].forEach(button=>{const active=button.title===team;button.classList.toggle('active',active);button.setAttribute('aria-pressed',String(active));});}
function highlightMultiverseLine(index){const team=index===null?null:D.teams[index];multiverseAllChart.data.datasets.forEach((dataset,i)=>{dataset.borderColor=index===null?multiverseColors[i]:(i===index?multiverseColors[i]:'rgba(160,170,180,.18)');dataset.backgroundColor=dataset.borderColor;dataset.borderWidth=i===index?4:1.5;dataset.pointRadius=i===index?3:0;});multiverseAllChart.$actualWins=team?multiverse.actual_wins?.[team]:null;const label=document.getElementById('multiverseAllLabel');label.textContent=team?`${team} · ${multiverse.actual_wins?.[team]??0} wins on the real schedule`:'Hover over or click a line to highlight a team.';label.style.color=index===null?'var(--muted)':multiverseColors[index];multiverseAllChart.update('none');}
const multiverseAllChart=new Chart(document.getElementById('multiverseAllChart'),{type:'line',data:{labels:multiverseBins.map(String),datasets:D.teams.map((team,index)=>({label:team,data:multiverseProbability(team),borderColor:multiverseColors[index],backgroundColor:multiverseColors[index],borderWidth:1.5,pointRadius:1,pointHoverRadius:5,tension:.18}))},options:{maintainAspectRatio:false,interaction:{mode:'nearest',intersect:false},plugins:{legend:{display:false},tooltip:{callbacks:{label:item=>`${D.teams[item.datasetIndex]}: ${item.raw.toFixed(2)}%`}}},scales:{x:{title:{display:true,text:'Wins'}},y:{beginAtZero:true,title:{display:true,text:'Schedule probability (%)'}}},onHover:(event,elements)=>{if(pinnedMultiverseIndex===null)highlightMultiverseLine(elements[0]?.datasetIndex??null);},onClick:(event,elements)=>{const index=elements[0]?.datasetIndex;if(index===undefined){pinnedMultiverseIndex=null;highlightMultiverseLine(null);}else{pinnedMultiverseIndex=pinnedMultiverseIndex===index?null:index;highlightMultiverseLine(pinnedMultiverseIndex);if(pinnedMultiverseIndex!==null)showMultiverseTeam(D.teams[pinnedMultiverseIndex]);}}}});
D.teams.forEach(team=>makeChoiceButton(multiverseTeamsHost,teamAbbrev(team),team,false,()=>{showMultiverseTeam(team);pinnedMultiverseIndex=D.teams.indexOf(team);highlightMultiverseLine(pinnedMultiverseIndex);}));
showMultiverseTeam(selectedMultiverseTeam);
const pieAcronyms={id:'pieAcronyms',afterDatasetsDraw(chart){if(chart.canvas.id!=='multiverseFirstPie'||!chart.chartArea)return;const arcs=chart.getDatasetMeta(0).data,ctx=chart.ctx;ctx.save();ctx.font='16px system-ui';ctx.textAlign='center';ctx.textBaseline='middle';ctx.fillStyle='#f4f7fa';arcs.forEach((arc,index)=>{const acronym=chart.$acronyms?.[index]||'',angle=arc.endAngle-arc.startAngle;if(!acronym||angle<=0)return;const radius=arc.outerRadius*.64,chord=2*radius*Math.sin(angle/2),needed=ctx.measureText(acronym).width+10;if(chord<needed)return;const mid=(arc.startAngle+arc.endAngle)/2,x=arc.x+Math.cos(mid)*radius,y=arc.y+Math.sin(mid)*radius;ctx.fillText(acronym,x,y);});ctx.restore();}};Chart.register(pieAcronyms);
function makePieChart(id,counts,title){const entries=D.teams.map(team=>[team,Number(counts[team]||0)]).filter(([,value])=>value>0);const chart=new Chart(document.getElementById(id),{type:'pie',data:{labels:entries.map(([team])=>teamAbbrev(team)),datasets:[{data:entries.map(([,value])=>value),backgroundColor:entries.map(([team])=>multiverseColors[D.teams.indexOf(team)]),borderColor:'#161d26',borderWidth:2}]},options:{maintainAspectRatio:false,plugins:{title:{display:true,text:title,font:{size:16}},legend:{position:'bottom'},tooltip:{callbacks:{label:item=>{const total=item.dataset.data.reduce((sum,value)=>sum+value,0),team=entries[item.dataIndex]?.[0]||item.label;return `${team}: ${item.raw.toLocaleString()} (${(100*item.raw/(total||1)).toFixed(1)}%)`;}}}}}});chart.$acronyms=entries.map(([team])=>teamAbbrev(team));chart.$teams=entries.map(([team])=>team);return chart;}
multiverseFirstPie=makePieChart('multiverseFirstPie',multiverse.first_place_counts||{},multiverse.first_place_label||'First-place finishes');highlightMultiversePie(selectedMultiverseTeam);

const liveWeeksHost=document.getElementById('liveWeeks'),liveMatchupsHost=document.getElementById('liveMatchups'),liveNote=document.getElementById('liveNote'),liveLineups=document.getElementById('liveLineups'),liveProjectionNote=document.getElementById('liveProjectionNote'),liveCache={};let selectedLiveWeek='',selectedLiveMatchup=0;
function makeChoiceButton(host,label,title,active,onClick){const b=document.createElement('button');b.type='button';b.className='team-button'+(active?' active':'');b.textContent=label;b.title=title;b.setAttribute('aria-label',title);b.setAttribute('aria-pressed',String(active));b.addEventListener('click',onClick);host.append(b);return b;}
const liveProjectionChart=new Chart(document.getElementById('liveProjectionChart'),{type:'scatter',data:{datasets:[]},options:{maintainAspectRatio:false,animation:false,interaction:{mode:'nearest',intersect:false},plugins:{legend:{position:'bottom',labels:{boxWidth:14,font:{size:11}}},tooltip:{callbacks:{label:item=>`${item.dataset.label}: ${Number(item.parsed.y).toFixed(4)} density`}}},scales:{x:{type:'linear',title:{display:true,text:'Fantasy points'},grid:{color:'rgba(139,152,165,.15)'}},y:{beginAtZero:true,title:{display:true,text:'Simulated density'},grid:{color:'rgba(139,152,165,.15)'},ticks:{maxTicksLimit:5}}}}});
function fillLiveWeeks(){const previewWeek=Number(D.matchup_preview?.week),keys=[...new Set([...Object.keys(D.matchup_history||{}).map(Number),...(D.live_weeks||[]).map(Number),...(D.matchup_preview?.matchups?.length&&Number.isFinite(previewWeek)?[previewWeek]:[])].filter(Number.isFinite))].sort((a,b)=>a-b);liveWeeksHost.replaceChildren();if(!keys.length){makeChoiceButton(liveWeeksHost,'—','No matchup projections or live snapshots available',false,()=>{});selectedLiveWeek='';showLive();return;}selectedLiveWeek=String(keys.includes(previewWeek)?previewWeek:keys[0]);keys.forEach(w=>makeChoiceButton(liveWeeksHost,'W'+w,'Week '+w+(w===D.current_week?' (current)':''),String(w)===selectedLiveWeek,()=>{selectedLiveWeek=String(w);selectedLiveMatchup=0;[...liveWeeksHost.children].forEach(button=>{const active=button.title==='Week '+w+(w===D.current_week?' (current)':'');button.classList.toggle('active',active);button.setAttribute('aria-pressed',String(active));});loadLive();}));}
function getPreviewForMatch(home,away){return (liveCache[selectedLiveWeek]?.previews||D.matchup_history?.[selectedLiveWeek]||(Number(selectedLiveWeek)===Number(D.matchup_preview?.week)?D.matchup_preview.matchups:[])).find(row=>row.home_team===home&&row.away_team===away)||null;}
function matchupLineupPairs(home,away,configuredSlots=[]){
 const canonical=slot=>({'RB/WR/TE':'FLEX',DST:'D/ST',DEF:'D/ST'}[String(slot).toUpperCase()]||String(slot).toUpperCase()),fallback=['QB','TQB','RB','RB/WR','WR','WR/TE','TE','FLEX','OP','DT','DE','DL','LB','CB','S','DB','DP','K','P','HC','D/ST'],order=[...new Set([...configuredSlots.map(canonical),...fallback])],slots=[...new Set([...home,...away].map(player=>canonical(player.slot||player.position||'')))];
 slots.sort((a,b)=>{const rank=slot=>order.includes(slot)?order.indexOf(slot):order.length;return rank(a)-rank(b)||a.localeCompare(b);});
 return slots.flatMap(slot=>{const left=home.filter(player=>canonical(player.slot||player.position||'')===slot),right=away.filter(player=>canonical(player.slot||player.position||'')===slot);return Array.from({length:Math.max(left.length,right.length)},(_,index)=>[left[index]||null,right[index]||null]);});
}
function renderLiveLineups(preview){
 liveLineups.replaceChildren();if(!preview){liveLineups.textContent='No lineup data for this week.';return;}
 const sides=[preview.home,preview.away],scroll=document.createElement('div'),table=document.createElement('table');scroll.className='matchup-mirror-scroll';table.className='matchup-mirror';
 const caption=document.createElement('caption');caption.textContent='Starter projections & actual points · ESPN';table.append(caption);
 const head=document.createElement('thead'),teams=document.createElement('tr');sides.forEach((side,i)=>{const th=document.createElement('th');th.colSpan=3;th.className=i?'matchup-away':'matchup-home';th.textContent=teamAbbrev(side.team);th.title=side.team;teams.append(th);});head.append(teams);
 const labels=document.createElement('tr');['Starter','Proj.','Actual','Actual','Proj.','Starter'].forEach((text,i)=>{const th=document.createElement('th');th.textContent=text;th.className=i<3?'matchup-home':'matchup-away';labels.append(th);});head.append(labels);table.append(head);
 const body=document.createElement('tbody');
 function cell(row,p,away){const name=document.createElement('td'),proj=document.createElement('td'),actual=document.createElement('td');[name,proj,actual].forEach(td=>td.className=away?'matchup-away':'matchup-home');name.classList.add('matchup-player');proj.classList.add('matchup-projected');actual.classList.add('matchup-points');
 if(p){const full=document.createElement('span'),short=document.createElement('span'),slot=document.createElement('small');full.className='matchup-full-name';full.textContent=p.name;short.className='matchup-short-name';short.textContent=p.position==='D/ST'?p.name.replace(' D/ST',''):p.name.replace(/^(\S)\S*\s+/,'$1. ');slot.className='matchup-slot';slot.textContent=p.slot||p.position;name.title=p.name;if(p.photo_url){const photo=document.createElement('img');photo.className='matchup-photo';photo.src=p.photo_url;photo.alt='';photo.loading='lazy';photo.onerror=()=>photo.remove();name.append(photo);}name.append(full,short,slot);proj.textContent=p.projected_points==null?'—':Number(p.projected_points).toFixed(1);actual.textContent=p.actual_points==null?'—':Number(p.actual_points).toFixed(1);}else{name.textContent='—';proj.textContent='—';actual.textContent='—';}row.append(...(away?[actual,proj,name]:[name,proj,actual]));}
 matchupLineupPairs(sides[0].players||[],sides[1].players||[],D.matchup_preview?.lineup_slot_order||[]).forEach(pair=>{const row=document.createElement('tr');cell(row,pair[0],false);cell(row,pair[1],true);body.append(row);});table.append(body);
 const foot=document.createElement('tfoot'),row=document.createElement('tr');sides.forEach((side,i)=>{const name=document.createElement('th'),proj=document.createElement('th'),actual=document.createElement('th');[name,proj,actual].forEach(td=>td.className=i?'matchup-away':'matchup-home');name.textContent='Total';proj.textContent=Number(side.projected_total||0).toFixed(1);actual.textContent=Number(side.actual_total??(side.players||[]).reduce((sum,p)=>sum+Number(p.actual_points||0),0)).toFixed(1);actual.classList.add('matchup-points');row.append(...(i?[actual,proj,name]:[name,proj,actual]));});foot.append(row);table.append(foot);scroll.append(table);liveLineups.append(scroll);
}
function renderProjectionDistribution(preview){
 document.getElementById('projectionCard').hidden=Number(selectedLiveWeek)<=Number(D.completed_week);
 liveProjectionChart.data.datasets=[];
 if(!preview){liveProjectionNote.textContent='No archived ESPN lineup projections are available for this week.';liveProjectionChart.options.scales.x.min=0;liveProjectionChart.options.scales.x.max=1;liveProjectionChart.update();return;}
 const teams=[preview.home,preview.away],palette=['#4da3ff','#f5a623'],eligible=teams.map((side,index)=>({side,index})).filter(({side})=>side.score_density?.length);
 if(!eligible.length){liveProjectionNote.textContent='ESPN did not return usable starter projections for this matchup.';liveProjectionChart.options.scales.x.min=0;liveProjectionChart.options.scales.x.max=1;liveProjectionChart.update();return;}
 let maximum=0;const curves=eligible.map(({side,index})=>{maximum=Math.max(maximum,...side.score_density.map(point=>point.y));return{type:'line',label:`${side.team} · simulated total`,data:side.score_density,borderColor:palette[index],backgroundColor:palette[index]+'22',borderWidth:2,pointRadius:0,tension:.25,fill:'origin'};});
 eligible.forEach(({side,index})=>{const mean=Number(side.live_total??side.projected_total??0);curves.push({type:'line',label:`${side.team} live projection · ${mean.toFixed(2)} pts`,data:[{x:mean,y:0},{x:mean,y:maximum*1.08}],borderColor:palette[index],borderDash:[7,5],borderWidth:1.8,pointRadius:0,fill:false});});
 const intervals=eligible.map(({side})=>side.score_interval95).filter(interval=>Array.isArray(interval)&&interval.length===2&&interval.every(Number.isFinite)),all=eligible.flatMap(({side})=>side.score_density),low=intervals.length?Math.min(...intervals.map(interval=>interval[0])):Math.min(...all.map(point=>point.x)),high=intervals.length?Math.max(...intervals.map(interval=>interval[1])):Math.max(...all.map(point=>point.x));liveProjectionChart.data.datasets=curves;liveProjectionChart.options.scales.x.min=high>low?low:low-.5;liveProjectionChart.options.scales.x.max=high>low?high:high+.5;liveProjectionChart.update();
 liveProjectionNote.textContent=teams.map(side=>`${side.team}: ${Number(side.live_total??side.projected_total??0).toFixed(2)} pts · ${Number(side.projected_sd||0).toFixed(2)} SD · ${Number(side.projection_count||0)}/${Number(side.starter_count||0)} starters projected`).join(' · ')+' · View spans each team’s central 95% of simulated totals (2.5th–97.5th percentiles). Full 10,000-draw simulations are unchanged; starter outcomes assumed independent.';
}
function clearLiveWinChart(home='Home',away='Away',message='No live snapshots recorded for this matchup yet.'){document.getElementById('liveTopTeam').textContent=teamAbbrev(home);document.getElementById('liveTopTeam').title=home;document.getElementById('liveBottomTeam').textContent=teamAbbrev(away);document.getElementById('liveBottomTeam').title=away;liveGameWindows=[];liveSamplingWindows=[];liveShadedSpans=[];liveTimestamps=[];liveChart.data.datasets[0].label=home+' win probability';liveChart.data.datasets[0].data=[];liveChart.data.datasets[1].data=[];liveChart.options.scales.x.min=0;liveChart.options.scales.x.max=1;liveChart.update();liveNote.textContent=message;}
function showLive(){const snap=liveCache[selectedLiveWeek],previewWeek=Number(selectedLiveWeek)===Number(D.matchup_preview?.week),previews=liveCache[selectedLiveWeek]?.previews||D.matchup_history?.[selectedLiveWeek]||(previewWeek?(D.matchup_preview?.matchups||[]):[]),matchups=snap?.matchups?.length?snap.matchups:previews.map(match=>[match.home_team,match.away_team]);liveMatchupsHost.replaceChildren();if(!matchups.length){liveLineups.replaceChildren();const empty=document.createElement('p');empty.className='matchup-lineup-empty';empty.textContent='No matchup preview is available for this week.';liveLineups.append(empty);renderProjectionDistribution(null);clearLiveWinChart();liveNote.textContent=snap?'No matchups found in the saved snapshot.':'No live snapshots recorded for this matchup yet.';makeChoiceButton(liveMatchupsHost,'—','No matchups available',false,()=>{});return;}if(selectedLiveMatchup>=matchups.length)selectedLiveMatchup=0;const order=matchups.map((_,index)=>index).sort((a,b)=>{const rank=index=>matchups[index].some(name=>String(name).toLowerCase()==='league manager')?0:1;return rank(a)-rank(b)||a-b;});order.forEach(index=>{const matchup=matchups[index],label=teamAbbrev(matchup[0])+' vs '+teamAbbrev(matchup[1]);makeChoiceButton(liveMatchupsHost,label,matchup[0]+' vs '+matchup[1],index===selectedLiveMatchup,()=>{selectedLiveMatchup=index;showLive();});});const i=selectedLiveMatchup,home=matchups[i]?.[0]||'Home',away=matchups[i]?.[1]||'Away',rows=snap?(snap.snaps||[]).filter(row=>row[1]?.[i]).sort((a,b)=>a[0]-b[0]):[],preview=getPreviewForMatch(home,away);renderLiveLineups(preview);renderProjectionDistribution(preview);if(!snap){clearLiveWinChart(home,away,'No live snapshots recorded for this matchup yet.');return;}document.getElementById('liveTopTeam').textContent=teamAbbrev(home);document.getElementById('liveTopTeam').title=home;document.getElementById('liveBottomTeam').textContent=teamAbbrev(away);document.getElementById('liveBottomTeam').title=away;liveGameWindows=(snap.game_windows?.[i]||[]).map(window=>[Number(window[0]),Number(window[1])]);liveSamplingWindows=(snap.sampling_windows||[]).map(window=>[Number(window[0]),Number(window[1])]);liveTimestamps=rows.map(row=>Number(row[0])*1000);const indexAt=timestamp=>{if(liveTimestamps.length<2)return 0;if(timestamp<=liveTimestamps[0])return 0;const last=liveTimestamps.length-1;if(timestamp>=liveTimestamps[last])return last;let low=0,high=last;while(high-low>1){const mid=(low+high)>>1;if(liveTimestamps[mid]<=timestamp)low=mid;else high=mid;}return low+(timestamp-liveTimestamps[low])/(liveTimestamps[high]-liveTimestamps[low]);};const asMillis=value=>value<1e12?value*1000:value,rawWindows=[...liveGameWindows,...liveSamplingWindows].map(window=>[asMillis(window[0]),asMillis(window[1])]).sort((a,b)=>a[0]-b[0]),merged=[];rawWindows.forEach(([start,end])=>{const last=merged.at(-1);if(last&&start<=last[1])last[1]=Math.max(last[1],end);else merged.push([start,end]);});liveShadedSpans=merged.map(([start,end])=>[indexAt(start),indexAt(end)]);const points=rows.map((row,index)=>({x:index,y:Number(row[1][i][2])}));liveChart.data.datasets[0].label=home+' win probability';liveChart.data.datasets[0].data=points;liveChart.data.datasets[1].data=points.map(point=>({x:point.x,y:50}));liveChart.options.scales.x.min=0;liveChart.options.scales.x.max=Math.max(1,points.length-1);liveChart.update();liveNote.textContent=rows.length?`${rows.length} snapshots · latest ${new Date(rows.at(-1)[0]*1000).toLocaleString()}`:'Waiting for game snapshots.';}
async function loadLive(){const week=selectedLiveWeek;if(!week||!/^\d+$/.test(week)){showLive();return;}try{const response=await fetch(`live_week_${week}.json?t=${Date.now()}`,{cache:'no-store'});if(response.ok)liveCache[week]=await response.json();}catch(_){}showLive();}
fillLiveWeeks();loadLive();

const ratingByTeam=new Map(D.trade_ratings.map(r=>[r.team_id,r]));const teamIdByName=new Map(D.teams.map(n=>[n,D.roster_team_ids[n]]));
function ratingClass(label){return label==='GM of the Year'?'gm':label==='Fleeced'?'fleeced':'inmix';}
const teamTradeChart=new Chart(document.getElementById('teamTradeChart'),{type:'line',data:{labels:[],datasets:[{label:'Raw net points (received − sent)',data:[],borderColor:colors[0],borderWidth:2.5,pointRadius:3,tension:.2,fill:{target:'origin',above:'rgba(63,185,80,.18)',below:'rgba(248,81,73,.18)'}},{label:'0 points',data:[],borderColor:'#a7b3c2',borderDash:[6,5],borderWidth:1.5,pointRadius:0,fill:false}]},options:{maintainAspectRatio:false,plugins:{title:{display:true,text:''},legend:{position:'bottom'}},interaction:{mode:'index',intersect:false},scales:{y:{min:-1,max:1,title:{display:true,text:'Cumulative fantasy points'},ticks:{precision:1}},x:{title:{display:true,text:'Week'}}}}});
const individualTradeCharts=new Set();
function renderTrades(selected){
  const tid=teamIdByName.get(selected),rating=ratingByTeam.get(String(tid));
  const badge=document.getElementById('teamRating');badge.className='badge '+ratingClass(rating?.rating||'');
  badge.textContent=rating?`${rating.rating} · Net ${rating.score.toFixed(2)} pts/week · ${rating.wins} wins / ${rating.losses} losses`:'No rating yet';
  const area=document.getElementById('teamTrades');
  individualTradeCharts.forEach(chart=>chart.destroy());individualTradeCharts.clear();area.replaceChildren();
  const list=D.trades.filter(t=>t.sides.some(s=>s.team===selected));
  const weekCount=Math.max(0,Number(D.completed_week)||0),weeklyNet=new Map(Array.from({length:weekCount},(_,i)=>[i+1,0])),weeklyStartedNet=new Map(Array.from({length:weekCount},(_,i)=>[i+1,0]));
  list.forEach(t=>{const side=t.sides.find(s=>s.team===selected);(side.weekly_points||[]).forEach(row=>{const week=Number(row.week);weeklyNet.set(week,(weeklyNet.get(week)||0)+Number(row.net||0));weeklyStartedNet.set(week,(weeklyStartedNet.get(week)||0)+Number(row.started_net||0));});});let runningNet=0,runningStartedNet=0;const cumulativeNet=[...weeklyNet.values()].map(points=>runningNet+=points),cumulativeStartedNet=[...weeklyStartedNet.values()].map(points=>runningStartedNet+=points);
  document.getElementById('teamTradeTitle').textContent=`${teamAbbrev(selected)} · cumulative trade points gained`;
  teamTradeChart.data.labels=[...weeklyNet.keys()].map(w=>'W'+w);
  const yMin=Math.min(0,...cumulativeNet),yMax=Math.max(0,...cumulativeNet);teamTradeChart.options.scales.y.min=yMin===yMax?-1:yMin;teamTradeChart.options.scales.y.max=yMin===yMax?1:yMax;
  teamTradeChart.data.datasets[0].data=cumulativeNet;teamTradeChart.data.datasets[1].data=cumulativeNet.map(()=>0);teamTradeChart.update();
  if(!list.length){const p=document.createElement('p');p.className='muted';p.textContent='No accepted trade records are available for this team.';area.append(p);return;}
  list.sort((a,b)=>b.week-a.week).forEach(t=>{
     const side=t.sides.find(s=>s.team===selected),card=document.createElement('div');card.className='trade-card';
    const layout=document.createElement('div');layout.className='trade-card-layout';
    const info=document.createElement('div');info.className='trade-card-info';
     const h=document.createElement('h3'),title=document.createElement('span');title.textContent=`Week ${t.week} · ${t.date} · ${t.sides.map(s=>teamAbbrev(s.team)).join(' ↔ ')}`;title.title=t.sides.map(s=>s.team).join(' ↔ ');
    const tradeBadge=document.createElement('span');tradeBadge.className='badge trade-rating '+ratingClass(side.rating);tradeBadge.textContent=side.rating;h.append(title,tradeBadge);
    const meta=document.createElement('p');meta.textContent=`Received: ${side.incoming.map(p=>p.name).join(', ')||'—'} (${side.incoming_points.toFixed(1)} pts) · Sent: ${side.outgoing.map(p=>p.name).join(', ')||'—'} (${side.outgoing_points.toFixed(1)} pts)`;
    const score=document.createElement('p');score.className='metric';score.textContent=`Net yield: ${side.net_points>=0?'+':''}${side.net_points.toFixed(1)} pts${side.points_per_week===null?'':` · ${side.points_per_week>=0?'+':''}${side.points_per_week.toFixed(2)} pts/week`}`;
    info.append(h,meta,score);layout.append(info);
    const visuals=document.createElement('div');visuals.className='trade-visuals';
    const flow=document.createElement('div');flow.className='trade-player-flow';
    function addFlowGroup(label,players){const group=document.createElement('div');group.className='trade-flow-group '+(label==='Sent'?'trade-sent':'trade-received');const caption=document.createElement('span');caption.className='trade-flow-label';caption.textContent=label;const list=document.createElement('div');list.className='trade-flow-players';(players||[]).forEach(player=>{const item=document.createElement('div');item.className='trade-flow-player';const image=document.createElement('img');image.src=player.photo_url||'';image.alt=player.name;image.loading='lazy';image.onerror=()=>{const fallback=document.createElement('span');fallback.className='roster-photo';fallback.style.display='grid';fallback.style.placeItems='center';fallback.textContent=String(player.name||'?').split(/\s+/).map(part=>part[0]||'').join('').slice(0,2).toUpperCase();item.replaceChildren(fallback,name);};const name=document.createElement('span');name.textContent=player.name;item.append(image,name);list.append(item);});if(!players?.length){const empty=document.createElement('span');empty.className='muted';empty.textContent='—';list.append(empty);}group.append(caption,list);flow.append(group);}
    addFlowGroup('Sent',side.outgoing);const arrow=document.createElement('span');arrow.className='trade-arrow';arrow.setAttribute('aria-label','traded for');arrow.textContent='→';flow.append(arrow);addFlowGroup('Received',side.incoming);visuals.append(flow);
    const chartBox=document.createElement('div');chartBox.className='trade-mini-chart';
    const rows=side.weekly_points||[];
    if(rows.length){
      const canvas=document.createElement('canvas');canvas.id='trade-'+encodeURIComponent(String(t.id));chartBox.append(canvas);
      const datasets=[{label:'Received total',data:rows.map(row=>side.incoming.reduce((sum,p)=>sum+Number(p.weekly_points?.[String(row.week)]||0),0)),borderColor:colors[0],backgroundColor:colors[0],pointRadius:4,fill:{target:1,above:'rgba(63,185,80,.18)',below:'rgba(248,81,73,.18)'}},{label:'Sent total',data:rows.map(row=>side.outgoing.reduce((sum,p)=>sum+Number(p.weekly_points?.[String(row.week)]||0),0)),borderColor:colors[1],backgroundColor:colors[1],pointRadius:4}];
      const chart=new Chart(canvas,{type:'line',data:{labels:rows.map(row=>'W'+row.week),datasets},options:{maintainAspectRatio:false,plugins:{legend:{position:'bottom'}},interaction:{mode:'index',intersect:false},scales:{y:{beginAtZero:true,title:{display:true,text:'Total fantasy points'}}}}});
      individualTradeCharts.add(chart);
    }else{chartBox.className+=' muted';chartBox.textContent='No post-trade scoring weeks yet.';chartBox.style.display='grid';chartBox.style.placeItems='center';chartBox.style.fontSize='12px';}
    visuals.append(chartBox);layout.append(visuals);card.append(layout);area.append(card);
  });
}document.getElementById('tradeNotice').textContent=D.trade_warning;document.getElementById('tradeNotice').style.display=D.trade_warning?'block':'none';const tradeButtons=fillTeamButtons('tradeTeams',renderTrades);
// Snapshot refresh: the workflow publishes at five-minute intervals.
setInterval(()=>{if(String(selectedLiveWeek)===String(D.current_week))loadLive();},60000);
__TRADE_CALCULATOR_JS__
const tradeCalculator=TradeCalculator.mount(document.getElementById('tradeCalculator'),D,{onChange:()=>queueMicrotask(()=>saveDashboardState())});
__SUGGESTED_TRADES_JS__
const suggestedTrades=SuggestedTrades.mount(document.getElementById('suggestedTrades'),D,()=>saveDashboardState());
const suggestedTab=document.querySelector('[data-trades-view="suggestions"]');
let lastSuggestedTap=-Infinity;
suggestedTab.addEventListener('click',event=>{const now=event.timeStamp,doubleTap=event.isTrusted&&now-lastSuggestedTap<500;lastSuggestedTap=event.isTrusted?now:-Infinity;suggestedTrades.enter(doubleTap?'real':'decoy');});
suggestedTab.addEventListener('dblclick',()=>suggestedTrades.enter('real'));
__PLAYOFF_SCENARIOS_JS__
__DASHBOARD_STATE__
__DASHBOARD_MOBILE_JS__
</script></body></html>'''.replace("__DATA__", data).replace(
        "__DASHBOARD_STATE__", (ROOT / "dashboard_state.js").read_text(encoding="utf-8")).replace(
        "__DASHBOARD_MOBILE_CSS__", (ROOT / "dashboard_mobile.css").read_text(encoding="utf-8")).replace(
        "__DASHBOARD_MOBILE_JS__", (ROOT / "dashboard_mobile.js").read_text(encoding="utf-8")).replace(
        "__TRADE_CALCULATOR_CSS__", (ROOT / "trade_calculator.css").read_text(encoding="utf-8")).replace(
        "__TRADE_CALCULATOR_JS__", (ROOT / "trade_calculator.js").read_text(encoding="utf-8")).replace("__PLAYOFF_SCENARIOS_JS__", (ROOT / "playoff_scenarios.js").read_text(encoding="utf-8")).replace("__SUGGESTED_TRADES_JS__", (ROOT / "suggested_trades.js").read_text(encoding="utf-8"))


def main():
    espn_s2 = os.getenv("ESPN_S2")
    swid = os.getenv("SWID")
    league = League(league_id=LEAGUE_ID, year=YEAR, espn_s2=espn_s2, swid=swid)
    payload = _build_payload(league)
    output = ROOT / "index.html"
    output.write_text(_html(payload), encoding="utf-8", newline="\n")
    print(f"Saved dashboard: {output}")
    if payload["trade_warning"]:
        print(payload["trade_warning"])


if __name__ == "__main__":
    main()
