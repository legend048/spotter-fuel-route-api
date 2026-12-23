from django.urls import path

from routing.views import HealthAPIView, RouteMapHTMLView, RoutePlanAPIView

urlpatterns = [
    path("", RouteMapHTMLView.as_view(), name="home-map"),
    path("api/health/", HealthAPIView.as_view(), name="api-health"),
    path("api/route/", RoutePlanAPIView.as_view(), name="api-route"),
    path("api/route/map/", RouteMapHTMLView.as_view(), name="api-route-map"),
]
