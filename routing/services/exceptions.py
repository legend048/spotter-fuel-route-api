class RoutePlanningError(Exception):
    status_code: int = 400


class InvalidLocationError(RoutePlanningError):
    status_code: int = 400


class LocationOutsideUSAError(RoutePlanningError):
    status_code: int = 400


class ExternalRoutingError(RoutePlanningError):
    status_code: int = 502


class UnreachableRouteError(RoutePlanningError):
    status_code: int = 422
