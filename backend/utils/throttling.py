from rest_framework.throttling import UserRateThrottle, AnonRateThrottle


class SubmissionRateThrottle(UserRateThrottle):
    scope = 'submissions'


class AuthRateThrottle(AnonRateThrottle):
    scope = 'auth'


class LoginRateThrottle(AnonRateThrottle):
    scope = 'login'
