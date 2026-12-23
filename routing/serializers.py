from rest_framework import serializers


class RouteRequestSerializer(serializers.Serializer):
    start = serializers.CharField(max_length=255)
    finish = serializers.CharField(max_length=255)
    initial_fuel_gallons = serializers.FloatField(
        required=False, default=50.0, min_value=0.0, max_value=50.0
    )
