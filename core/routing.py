from django.urls import path

from .communication_consumers import StaffCommunicationConsumer


websocket_urlpatterns = [
    path("ws/staff/communications/", StaffCommunicationConsumer.as_asgi()),
]
