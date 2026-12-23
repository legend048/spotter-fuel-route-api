from urllib.parse import urlencode

from django.shortcuts import render
from django.views import View
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from routing.models import FuelStation
from routing.serializers import RouteRequestSerializer
from routing.services.exceptions import RoutePlanningError
from routing.services.planner import plan_fuel_route


class HealthAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request) -> Response:
        return Response(
            {
                "status": "ok",
                "fuel_stations_loaded": FuelStation.objects.count(),
            }
        )


class RoutePlanAPIView(APIView):
    permission_classes = [AllowAny]

    def _handle_request(self, request, data) -> Response:
        serializer = RouteRequestSerializer(data=data)
        if not serializer.is_valid():
            return Response(
                {"error": "Invalid request parameters.", "details": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        start = serializer.validated_data["start"]
        finish = serializer.validated_data["finish"]
        initial_fuel_gallons = serializer.validated_data["initial_fuel_gallons"]

        try:
            result = plan_fuel_route(
                start, finish, initial_fuel_gallons=initial_fuel_gallons
            )
        except RoutePlanningError as exc:
            return Response({"error": str(exc)}, status=exc.status_code)

        map_params = {"start": start, "finish": finish}
        if initial_fuel_gallons != 50.0:
            map_params["initial_fuel_gallons"] = initial_fuel_gallons
        result["map"]["interactive_map_url"] = request.build_absolute_uri(
            f"/api/route/map/?{urlencode(map_params)}"
        )
        return Response(result, status=status.HTTP_200_OK)

    def get(self, request) -> Response:
        return self._handle_request(request, request.query_params)

    def post(self, request) -> Response:
        return self._handle_request(request, request.data)


class RouteMapHTMLView(View):
    def get(self, request):
        start = request.GET.get("start", "").strip()
        finish = request.GET.get("finish", "").strip()
        initial_raw = request.GET.get("initial_fuel_gallons", "").strip()

        context: dict = {
            "start": start,
            "finish": finish,
            "initial_fuel_gallons": initial_raw or "50",
            "result": None,
            "error": None,
            "api_url": None,
        }

        if start and finish:
            try:
                initial_gal = float(initial_raw) if initial_raw else 50.0
                if not (0.0 <= initial_gal <= 50.0):
                    raise ValueError("initial_fuel_gallons must be between 0 and 50.")
                result = plan_fuel_route(
                    start, finish, initial_fuel_gallons=initial_gal
                )
                params = {"start": start, "finish": finish}
                if initial_gal != 50.0:
                    params["initial_fuel_gallons"] = initial_gal
                context["result"] = result
                context["api_url"] = f"/api/route/?{urlencode(params)}"
            except (RoutePlanningError, ValueError) as exc:
                context["error"] = str(exc)

        return render(request, "routing/map.html", context)
