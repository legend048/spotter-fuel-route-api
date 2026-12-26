from dataclasses import dataclass

from routing.services.exceptions import UnreachableRouteError
from routing.services.spatial import CorridorStation

EPS = 1e-9
SAME_MILE_EPS = 0.05
BUCKET_MILES = 3.0
INF = 1e18


@dataclass(frozen=True, slots=True)
class FuelStopPlan:
    stop_number: int
    corridor_station: CorridorStation
    tank_on_arrival_gallons: float
    gallons_purchased: float
    tank_on_departure_gallons: float
    cost_usd: float


@dataclass(frozen=True, slots=True)
class OptimizationResult:
    stops: list[FuelStopPlan]
    total_gallons_purchased: float
    total_fuel_cost_usd: float
    total_trip_fuel_consumed_gallons: float
    initial_tank_gallons: float
    ending_tank_gallons: float
    cheapest_station_on_route: CorridorStation | None


def _prune_co_located_stations(stations: list[CorridorStation]) -> list[CorridorStation]:
    """Sort stations along the route and drop strictly worse co-located stations."""
    ordered = sorted(
        stations,
        key=lambda cs: (
            cs.distance_from_start_miles,
            cs.station.retail_price,
            cs.off_route_miles,
            cs.station.opis_truckstop_id,
        ),
    )
    pruned: list[CorridorStation] = []
    for cs in ordered:
        if (
            pruned
            and abs(cs.distance_from_start_miles - pruned[-1].distance_from_start_miles)
            < SAME_MILE_EPS
        ):
            # Keep whichever is strictly cheaper (or closer to route on a tie).
            if cs.station.retail_price < pruned[-1].station.retail_price - EPS:
                pruned[-1] = cs
            elif (
                abs(cs.station.retail_price - pruned[-1].station.retail_price) <= EPS
                and cs.off_route_miles < pruned[-1].off_route_miles
            ):
                pruned[-1] = cs
            continue
        pruned.append(cs)
    return pruned


def _prune_bucketed_stations(
    stations: list[CorridorStation], bucket_miles: float = BUCKET_MILES
) -> list[CorridorStation]:
    """Keep the cheapest station in each highway bucket (e.g. 3 miles)."""
    ordered = sorted(
        stations,
        key=lambda cs: (
            cs.distance_from_start_miles,
            cs.station.retail_price,
            cs.off_route_miles,
            cs.station.opis_truckstop_id,
        ),
    )
    if not ordered:
        return []
    pruned: list[CorridorStation] = []
    cur_bucket = int(ordered[0].distance_from_start_miles // bucket_miles)
    best = ordered[0]
    for cs in ordered[1:]:
        bucket = int(cs.distance_from_start_miles // bucket_miles)
        if bucket == cur_bucket:
            if (cs.station.retail_price, cs.off_route_miles, cs.station.opis_truckstop_id) < (
                best.station.retail_price,
                best.off_route_miles,
                best.station.opis_truckstop_id,
            ):
                best = cs
        else:
            pruned.append(best)
            cur_bucket = bucket
            best = cs
    pruned.append(best)
    return pruned


def _is_reachable_chain(
    stations: list[CorridorStation],
    total_distance_miles: float,
    initial_range: float,
    max_range_miles: float,
) -> bool:
    if not stations:
        return False
    if stations[0].distance_from_start_miles > initial_range + EPS:
        return False
    for i in range(len(stations) - 1):
        if stations[i + 1].distance_from_start_miles - stations[i].distance_from_start_miles > (
            max_range_miles + EPS
        ):
            return False
    return total_distance_miles - stations[-1].distance_from_start_miles <= max_range_miles + EPS


def optimize_fuel_stops(
    total_distance_miles: float,
    corridor_stations: list[CorridorStation],
    max_range_miles: float = 500.0,
    mpg: float = 10.0,
    initial_tank_gallons: float | None = None,
    stop_overhead_usd: float = 3.0,
) -> OptimizationResult:
    """Solve optimal refueling using 3-mile bucket pruning + O(N * W) KMM DP.

    Buckets corridor stations into 3-mile segments keeping the cheapest per bucket
    (falling back to 0.05-mile co-location pruning if a bucket boundary would break
    reachability), then runs window-bounded Khuller-Malekian-Mestre DP over the
    500-mile range window `W`.

    `stop_overhead_usd` is a virtual per-stop penalty used solely in the DP objective
    so an extra highway stop is only taken when it saves at least that much fuel cost
    (eliminating 1-gallon micro-stops). Reported `cost_usd` and `total_fuel_cost_usd`
    always reflect pure pump spend (`gallons_purchased * retail_price`).
    """
    tank_capacity = max_range_miles / mpg
    start_tank = tank_capacity if initial_tank_gallons is None else float(initial_tank_gallons)
    if start_tank < -EPS or start_tank > tank_capacity + EPS:
        raise ValueError(f"initial_tank_gallons must be between 0 and {tank_capacity}")

    trip_consumed = total_distance_miles / mpg
    cheapest_station = (
        min(
            corridor_stations,
            key=lambda cs: (
                cs.station.retail_price,
                cs.off_route_miles,
                cs.distance_from_start_miles,
            ),
        )
        if corridor_stations
        else None
    )

    if total_distance_miles <= EPS:
        return OptimizationResult(
            stops=[],
            total_gallons_purchased=0.0,
            total_fuel_cost_usd=0.0,
            total_trip_fuel_consumed_gallons=0.0,
            initial_tank_gallons=start_tank,
            ending_tank_gallons=start_tank,
            cheapest_station_on_route=cheapest_station,
        )

    in_bounds = [
        cs
        for cs in corridor_stations
        if -EPS <= cs.distance_from_start_miles <= total_distance_miles + EPS
    ]

    # Starting fuel already reaches the destination: zero stops required.
    if total_distance_miles <= start_tank * mpg + EPS:
        return OptimizationResult(
            stops=[],
            total_gallons_purchased=0.0,
            total_fuel_cost_usd=0.0,
            total_trip_fuel_consumed_gallons=trip_consumed,
            initial_tank_gallons=start_tank,
            ending_tank_gallons=max(0.0, start_tank - trip_consumed),
            cheapest_station_on_route=cheapest_station,
        )

    if not in_bounds:
        raise UnreachableRouteError(
            f"No fuel stations found along the {total_distance_miles:.1f}-mile route."
        )

    initial_range = start_tank * mpg
    stations = _prune_bucketed_stations(in_bounds, BUCKET_MILES)
    if not _is_reachable_chain(stations, total_distance_miles, initial_range, max_range_miles):
        stations = _prune_co_located_stations(in_bounds)

    # Verify reachability across start -> stations -> destination.
    if stations[0].distance_from_start_miles > initial_range + EPS:
        raise UnreachableRouteError(
            f"First fuel station is {stations[0].distance_from_start_miles:.1f} miles from start, "
            f"exceeding initial range of {initial_range:.1f} miles."
        )
    for i in range(len(stations) - 1):
        gap = stations[i + 1].distance_from_start_miles - stations[i].distance_from_start_miles
        if gap > max_range_miles + EPS:
            raise UnreachableRouteError(
                f"Unreachable gap of {gap:.1f} miles between fuel stations "
                f"(exceeds max range of {max_range_miles:.1f} miles)."
            )
    final_gap = total_distance_miles - stations[-1].distance_from_start_miles
    if final_gap > max_range_miles + EPS:
        raise UnreachableRouteError(
            f"Last fuel station is {final_gap:.1f} miles from finish, "
            f"exceeding max range of {max_range_miles:.1f} miles."
        )

    # Node 0 = start (departing with start_tank gallons at cost 0).
    # Nodes 1..N = pruned stations, Node M = N + 1 = finish.
    penalty = max(float(stop_overhead_usd), 1e-4)
    miles = [0.0] + [cs.distance_from_start_miles for cs in stations] + [total_distance_miles]
    prices = [0.0] + [cs.station.retail_price for cs in stations] + [0.0]
    finish_idx = len(miles) - 1

    # F[i]: min objective to depart node i with full tank (start_tank at i=0, tank_capacity else).
    # A[i]: min objective to arrive at node i with 0 gallons before paying stop overhead at i.
    full_cost = [INF] * (finish_idx + 1)
    empty_cost = [INF] * (finish_idx + 1)
    full_prev: list[tuple | None] = [None] * (finish_idx + 1)
    empty_prev: list[tuple | None] = [None] * (finish_idx + 1)
    full_cost[0] = 0.0

    for i in range(finish_idx):
        cap_i = start_tank if i == 0 else tank_capacity
        price_i = prices[i]
        mile_i = miles[i]

        # 1) Transitions from arriving empty at station i.
        if i >= 1 and empty_cost[i] < INF:
            cand_fill = empty_cost[i] + penalty + tank_capacity * price_i
            if cand_fill < full_cost[i]:
                full_cost[i] = cand_fill
                full_prev[i] = ("A_fill", i, tank_capacity)

            for j in range(i + 1, finish_idx + 1):
                dist_ij = miles[j] - mile_i
                if dist_ij > max_range_miles + EPS:
                    break
                gal = dist_ij / mpg
                cand_j = empty_cost[i] + penalty + gal * price_i
                if cand_j < empty_cost[j]:
                    empty_cost[j] = cand_j
                    empty_prev[j] = ("A_part", i, gal)

        # 2) Partial-fill bridge: depart u full -> buy partial at i -> arrive empty at w.
        if i >= 1:
            # Handle u = 0 explicitly because start_tank may differ from tank_capacity.
            if mile_i <= start_tank * mpg + EPS and full_cost[0] < INF:
                for w in range(i + 1, finish_idx + 1):
                    if miles[w] - mile_i > max_range_miles + EPS:
                        break
                    gal = miles[w] / mpg - start_tank
                    if gal > 1e-7:
                        cand_w = full_cost[0] + penalty + gal * price_i
                        if cand_w < empty_cost[w]:
                            empty_cost[w] = cand_w
                            empty_prev[w] = ("F_bridge", 0, i, gal)

            # Two-pointer sliding min over 1 <= u < i (all depart with tank_capacity).
            u_start = i - 1
            while u_start >= 1 and mile_i - miles[u_start] <= max_range_miles + EPS:
                u_start -= 1
            cur_u = u_start + 1
            best_base = INF
            best_u = -1

            for w in range(i + 1, finish_idx + 1):
                if miles[w] - mile_i > max_range_miles + EPS:
                    break
                while cur_u < i and miles[w] - miles[cur_u] >= max_range_miles - EPS:
                    if full_cost[cur_u] < INF:
                        val = full_cost[cur_u] - (miles[cur_u] / mpg + tank_capacity) * price_i
                        if val < best_base:
                            best_base = val
                            best_u = cur_u
                    cur_u += 1
                if best_u != -1:
                    gal = (miles[w] - miles[best_u]) / mpg - tank_capacity
                    if gal > 1e-7:
                        cand_w = best_base + penalty + (miles[w] / mpg) * price_i
                        if cand_w < empty_cost[w]:
                            empty_cost[w] = cand_w
                            empty_prev[w] = ("F_bridge", best_u, i, gal)

        # 3) Top up to full at station v < finish_idx after departing node i full.
        if full_cost[i] < INF:
            max_reach_i = cap_i * mpg + EPS
            for v in range(i + 1, finish_idx):
                dist_iv = miles[v] - mile_i
                if dist_iv > max_reach_i:
                    break
                rem = cap_i - dist_iv / mpg
                gal = tank_capacity - rem
                if gal > 1e-7:
                    cand_v = full_cost[i] + penalty + gal * prices[v]
                    if cand_v < full_cost[v]:
                        full_cost[v] = cand_v
                        full_prev[v] = ("F_topup", i, v, gal)

    # Pick cheapest feasible arrival state at destination node.
    best_obj = empty_cost[finish_idx]
    end_state: tuple[str, int] = ("A", finish_idx)
    for u in range(finish_idx):
        cap_u = start_tank if u == 0 else tank_capacity
        if miles[finish_idx] - miles[u] <= cap_u * mpg + EPS and full_cost[u] < best_obj:
            best_obj = full_cost[u]
            end_state = ("F", u)

    if best_obj >= INF:
        raise UnreachableRouteError(
            f"Unable to find a valid refueling plan for {total_distance_miles:.1f}-mile route."
        )

    # Backtrack selected (station_idx, gallons_purchased) pairs.
    chosen: list[tuple[int, float]] = []
    mode, node = end_state
    while not (mode == "F" and node == 0):
        if mode == "F":
            rec = full_prev[node]
            assert rec is not None
            if rec[0] == "A_fill":
                _, st_idx, gal = rec
                chosen.append((st_idx, gal))
                mode, node = "A", st_idx
            else:
                _, prev_u, st_idx, gal = rec
                chosen.append((st_idx, gal))
                mode, node = "F", prev_u
        else:
            rec = empty_prev[node]
            assert rec is not None
            if rec[0] == "A_part":
                _, st_idx, gal = rec
                chosen.append((st_idx, gal))
                mode, node = "A", st_idx
            else:
                _, prev_u, st_idx, gal = rec
                chosen.append((st_idx, gal))
                mode, node = "F", prev_u

    chosen.reverse()

    # Forward simulate to produce exact arrival/departure tank levels and pump costs.
    tank = start_tank
    cur_mile = 0.0
    stops: list[FuelStopPlan] = []
    for st_idx, buy in chosen:
        cs = stations[st_idx - 1]
        leg_gal = (cs.distance_from_start_miles - cur_mile) / mpg
        tank = max(0.0, tank - leg_gal)
        cur_mile = cs.distance_from_start_miles
        buy_clamped = min(max(0.0, buy), max(0.0, tank_capacity - tank))
        dep_tank = tank + buy_clamped
        stop_cost = round(buy_clamped * cs.station.retail_price, 2)
        stops.append(
            FuelStopPlan(
                stop_number=len(stops) + 1,
                corridor_station=cs,
                tank_on_arrival_gallons=tank,
                gallons_purchased=buy_clamped,
                tank_on_departure_gallons=dep_tank,
                cost_usd=stop_cost,
            )
        )
        tank = dep_tank

    tank = max(0.0, tank - (total_distance_miles - cur_mile) / mpg)
    total_gallons = sum(stop.gallons_purchased for stop in stops)
    total_cost = round(sum(stop.cost_usd for stop in stops), 2)

    return OptimizationResult(
        stops=stops,
        total_gallons_purchased=total_gallons,
        total_fuel_cost_usd=total_cost,
        total_trip_fuel_consumed_gallons=trip_consumed,
        initial_tank_gallons=start_tank,
        ending_tank_gallons=tank,
        cheapest_station_on_route=cheapest_station,
    )
