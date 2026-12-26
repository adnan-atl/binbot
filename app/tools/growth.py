"""The private page of how we're growing (app/services/growth.py). On the server:

    docker exec binny-api-1 python -m app.tools.growth     # prints its address
"""
from app.core.config import get_settings
from app.services.growth import token

if __name__ == "__main__":
    t = token()
    print(f"{get_settings().public_base_url.rstrip('/')}/check/{t}" if t else "No server key, so no page")
