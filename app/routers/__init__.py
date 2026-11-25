from app.routers.admin import router as admin_router
from app.routers.admin_extras import router as admin_extras_router
from app.routers.admin_sms import router as admin_sms_router
from app.routers.admin_notification_templates import (
    router as admin_notification_templates_router,
)
from app.routers.admin_payouts import router as admin_payouts_router
from app.routers.auth import router as auth_router
from app.routers.phone_auth import router as phone_auth_router
from app.routers.availability import router as availability_router
from app.routers.cart import router as cart_router
from app.routers.chat import router as chat_router
from app.routers.earnings import router as earnings_router
from app.routers.payments import router as payments_router
from app.routers.payout_accounts import router as payout_accounts_router
from app.routers.products import router as products_router
from app.routers.therapist_payouts import router as therapist_payouts_router
from app.routers.reports import router as reports_router
from app.routers.reviews import router as reviews_router
from app.routers.service import router as service_router
from app.routers.sessions import router as sessions_router
from app.routers.settings import router as settings_router
from app.routers.therapist_application import router as therapist_application_router
from app.routers.therapists import router as therapists_router
from app.routers.uploads import router as uploads_router
from app.routers.patients import router as patients_router
from app.routers.clinics import router as clinics_router
from app.routers.packages import router as packages_router
from app.routers.rate_change import router as rate_change_router
from app.routers.notifications import router as notifications_router
from app.routers.points import router as points_router
from app.routers.referrals import router as referrals_router
from app.routers.coverage import router as coverage_router
from app.routers.consent import router as consent_router
from app.routers.service_area import router as service_area_router
from app.routers.clinic_uploads import router as clinic_uploads_router
from app.routers.therapist_work import router as therapist_work_router
from app.routers.therapist_portfolio import (
    admin_router as admin_portfolio_router,
    router as therapist_portfolio_router,
)
