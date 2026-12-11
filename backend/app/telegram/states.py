from aiogram.fsm.state import State, StatesGroup


class MainMenu(StatesGroup):
    MAIN = State()


class TrialCheck(StatesGroup):
    MAIN = State()


class Subscriptions(StatesGroup):
    LIST = State()
    CONNECT = State()
    CARD = State()
    DEVICES = State()
    DEVICE = State()
    DEVICE_RENAME = State()
    DEVICE_CONFIRM_DELETE = State()
    DEVICE_CONFIRM_DELETE_ALL = State()
    DEVICE_CONFIRM_REISSUE = State()


class Purchase(StatesGroup):
    PLAN = State()
    DURATION = State()
    METHOD = State()
    EMAIL = State()
    CONFIRM = State()
    PAY = State()
    LINK_CHOICE = State()
    NEW_CHOICE = State()


class PaymentResult(StatesGroup):
    SUCCESS = State()
    FAILED = State()
    CANCELED = State()


class Promocode(StatesGroup):
    INPUT = State()
    TARGET = State()
    CONFIRM = State()


class Referrals(StatesGroup):
    MAIN = State()
    REDEEM_AMOUNT = State()
    REDEEM_TARGET = State()
    ABOUT = State()
    CONFIRM_RESET_CODE = State()
