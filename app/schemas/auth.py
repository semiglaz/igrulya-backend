from pydantic import BaseModel, EmailStr, Field, model_validator

class RegisterRequest(BaseModel):
    email: EmailStr | None = None
    phone: str | None = Field(default=None, min_length=7, max_length=32)
    password: str = Field(min_length=10, max_length=128)
    password_confirm: str = Field(min_length=10, max_length=128)
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    privacy_policy_accepted: bool = False
    pdn_transfer_accepted: bool = False
    marketing_consent_accepted: bool = False
    referral_code: str | None = Field(default=None, max_length=24)

    @model_validator(mode="after")
    def require_contact(self):
        if self.password != self.password_confirm:
            raise ValueError("Пароли не совпадают")
        self.first_name = self.first_name.strip()
        self.last_name = self.last_name.strip()
        if not self.first_name or not self.last_name:
            raise ValueError("Укажите имя и фамилию")
        if not self.email:
            raise ValueError("Для регистрации требуется email для подтверждения аккаунта")
        if not self.privacy_policy_accepted:
            raise ValueError("Для регистрации необходимо подтвердить согласие на обработку персональных данных")
        return self

class LoginRequest(BaseModel):
    identifier: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=128)
    totp_code: str | None = Field(default=None, min_length=6, max_length=32)

class StaffMfaSetupRequest(BaseModel):
    identifier: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=128)

class StaffMfaConfirmRequest(StaffMfaSetupRequest):
    code: str = Field(min_length=6, max_length=32)

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int

class StaffMfaSetupResponse(BaseModel):
    secret: str
    otpauth_uri: str

class StaffMfaSetupCompleteResponse(TokenResponse):
    recovery_codes: list[str]

class UserResponse(BaseModel):
    id: str
    email: str | None
    phone: str | None
    is_email_verified: bool
    is_phone_verified: bool
    is_active: bool


class RegisterResponse(BaseModel):
    registered: bool = True
    email: EmailStr
    verification_required: bool = True
    message: str

class EmailRequest(BaseModel):
    email: EmailStr

class TokenActionRequest(BaseModel):
    token: str = Field(min_length=20, max_length=256)

class PasswordResetRequest(BaseModel):
    token: str = Field(min_length=20, max_length=256)
    password: str = Field(min_length=10, max_length=128)
    password_confirm: str = Field(min_length=10, max_length=128)

    @model_validator(mode="after")
    def passwords_match(self):
        if self.password != self.password_confirm:
            raise ValueError("Пароли не совпадают")
        return self
