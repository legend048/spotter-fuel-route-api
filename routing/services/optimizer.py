from dataclasses import dataclass

from routing.services.exceptions import UnreachableRouteError
from routing.services.spatial import CorridorStation

EPS = 1e-9
SAME_MILE_EPS = 0.05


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


def _prune_co_located_stations(
    stations: list[CorridorStation],
) -> list[CorridorStation]:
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


def optimize_fuel_stops(
    total_distance_miles: float,
    corridor_stations: list[CorridorStation],
    max_range_miles: float = 500.0,
    mpg: float = 10.0,
    initial_tank_gallons: float | None = None,
) -> OptimizationResult:
    """Solve optimal refueling using Khuller-Malekian-Mestre greedy lookahead.

    Tie-break rule: when an equal-priced station is reachable on the current tank
    and keeps the next strictly cheaper station (or the end of range) reachable,
    defer buying to minimize total number of stops without increasing cost.
    """
    tank_capacity = max_range_miles / mpg
    start_tank = (
        tank_capacity if initial_tank_gallons is None else float(initial_tank_gallons)
    )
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

    # Filter to route bounds [0, total_distance_miles].
    in_bounds = [
        cs
        for cs in corridor_stations
        if -EPS <= cs.distance_from_start_miles <= total_distance_miles + EPS
    ]
    stations = _prune_co_located_stations(in_bounds)

    # If starting fuel already reaches the destination, zero stops are required.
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

    if not stations:
        raise UnreachableRouteError(
            f"No fuel stations found along the {total_distance_miles:.1f}-mile route."
        )

    # Verify reachability across start -> stations -> destination.
    initial_range = start_tank * mpg
    if stations[0].distance_from_start_miles > initial_range + EPS:
        raise UnreachableRouteError(
            f"First fuel station is {stations[0].distance_from_start_miles:.1f} miles from start, "
            f"exceeding initial range of {initial_range:.1f} miles."
        )
    for i in range(len(stations) - 1):
        gap = (
            stations[i + 1].distance_from_start_miles
            - stations[i].distance_from_start_miles
        )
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

    # Append destination sentinel with price -1.0 so reaching the finish beats buying extra gas.
    miles = [cs.distance_from_start_miles for cs in stations] + [total_distance_miles]
    prices = [cs.station.retail_price for cs in stations] + [-1.0]
    n_stations = len(stations)

    tank = start_tank
    cur_mile = 0.0
    stops: list[FuelStopPlan] = []

    for k in range(n_stations):
        mile_k = miles[k]
        price_k = prices[k]
        leg_gallons = (mile_k - cur_mile) / mpg
        tank = max(0.0, tank - leg_gallons)
        cur_mile = mile_k

        # If current tank already reaches the destination, no need to buy any more fuel.
        if total_distance_miles - cur_mile <= tank * mpg + EPS:
            break

        # Find first strictly cheaper reachable node (real station or destination sentinel).
        j_cheaper: int | None = None
        for j in range(k + 1, n_stations + 1):
            if miles[j] - cur_mile > max_range_miles + EPS:
                break
            if prices[j] < price_k - EPS:
                j_cheaper = j
                break

        # Equal-price tie-break: defer buying if an equal-priced station is reachable now
        # and keeps j_cheaper reachable (or lets us continue without extra cost).
        defer_purchase = False
        current_reach_mile = cur_mile + tank * mpg
        for j in range(k + 1, n_stations):
            if miles[j] > current_reach_mile + EPS:
                break
            if abs(prices[j] - price_k) <= EPS:
                if (
                    j_cheaper is None
                    or miles[j_cheaper] - miles[j] <= max_range_miles + EPS
                ):
                    defer_purchase = True
                    break

        if defer_purchase:
            buy = 0.0
        elif j_cheaper is not None:
            needed = (miles[j_cheaper] - cur_mile) / mpg
            buy = max(0.0, min(tank_capacity - tank, needed - tank))
        else:
            buy = max(0.0, tank_capacity - tank)

        if buy > 1e-6:
            dep_tank = tank + buy
            stop_cost = round(buy * price_k, 2)
            stops.append(
                FuelStopPlan(
                    stop_number=len(stops) + 1,
                    corridor_station=stations[k],
                    tank_on_arrival_gallons=tank,
                    gallons_purchased=buy,
                    tank_on_departure_gallons=dep_tank,
                    cost_usd=stop_cost,
                )
            )
            tank = dep_tank

    # Consume fuel for the remaining leg to destination.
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
