from fastapi_mongo_base.utils import usso_routes

from utils.not_found import NotFoundIs404Mixin

from .models import Configuration
from .schemas import Config


class ConfigRouter(NotFoundIs404Mixin, usso_routes.AbstractTenantUSSORouter):
    model = Configuration
    schema = Config


router = ConfigRouter().router
