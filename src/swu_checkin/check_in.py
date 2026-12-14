import json
import os
import time
from datetime import datetime
from getpass import getpass
from zoneinfo import ZoneInfo

import requests

from .cache import CheckinContext
from .get_info import debug_print, get_dormitory, get_student_id, get_token, get_transition_today

BEIJING_TZ = ZoneInfo("Asia/Shanghai")

STATUS_MESSAGES = {
    0: "今日无签到记录",
    1: "签到成功",
    2: "已签到",
    3: "登录失败",
    4: "网络错误或数据异常",
    5: "请假期间无需签到",
}

# 终态不重试: 成功 / 已签到 / 请假 / 登录失败
# 登录失败已在 get_token 内重试. 外层只重试任务未生成和网络异常
RETRYABLE_STATUS = {0, 4}
DEFAULT_TIMEOUT = 30
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_RETRY_DELAY = 8

# getDormitory 不再下发坐标时, 按签到地点关键字兜底常用校区中心坐标 (GCJ-02)
_FALLBACK_CAMPUS_COORDINATES: tuple[tuple[str, dict[str, float]], ...] = (
    ("荣昌校区", {"latitude": 29.395969, "longitude": 105.578956}),
)


def _now_beijing() -> datetime:
    return datetime.now(BEIJING_TZ)


def _parse_beijing_datetime(value: str) -> datetime:
    """请假接口返回的时间没有时区, 按北京时间解释."""
    return datetime.strptime(value, "%Y-%m-%d %H:%M").replace(tzinfo=BEIJING_TZ)


def _beijing_date_str(now: datetime | None = None) -> str:
    current = _now_beijing() if now is None else now
    if current.tzinfo is None:
        current = current.replace(tzinfo=BEIJING_TZ)
    return current.astimezone(BEIJING_TZ).strftime("%Y-%m-%d")


def _is_on_leave(start_text: str, end_text: str, now: datetime | None = None) -> bool:
    current = _now_beijing() if now is None else now
    if current.tzinfo is None:
        current = current.replace(tzinfo=BEIJING_TZ)
    start = _parse_beijing_datetime(start_text)
    end = _parse_beijing_datetime(end_text)
    return start <= current <= end


def _env_int(names: list[str] | str, default: int) -> int:
    if isinstance(names, str):
        names = [names]
    for name in names:
        raw = os.getenv(name, "").strip()
        if not raw:
            continue
        try:
            value = int(raw)
            if value > 0:
                return value
        except ValueError:
            continue
    return default


def _check_vacation_enabled(ctx: CheckinContext, timeout: int) -> bool:
    """检查是否在请假期间"""
    headers = {"fighter-auth-token": ctx.token}
    url = "https://of.swu.edu.cn/gateway/fighter-baida/api/xsqjxj/listSelfLeaveData?pageNum=1&pageSize=10"

    try:
        response = ctx.session.get(url=url, headers=headers, timeout=timeout)
        data = response.json().get("data", {})
        records = data.get("records", [])

        if not records:
            return False

        latest = records[0]
        if latest.get("lcztmc") != "已同意":
            return False

        return _is_on_leave(latest["kssj"], latest["jssj"])
    except (requests.exceptions.RequestException, KeyError, ValueError):
        return False


def _as_coordinate(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    return number


def _column_coordinates(item: dict) -> tuple[float, float] | None:
    """经纬度可能在列本身, 也可能嵌在 value 里, 且不再带 prop=qddz."""
    latitude = _as_coordinate(item.get("latitude"))
    longitude = _as_coordinate(item.get("longitude"))
    value = item.get("value")
    if isinstance(value, dict):
        if latitude is None:
            latitude = _as_coordinate(value.get("latitude"))
        if longitude is None:
            longitude = _as_coordinate(value.get("longitude"))
    if latitude is None or longitude is None:
        return None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None
    return latitude, longitude


def _column_text(item: dict) -> str | None:
    value = item.get("value")
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def _env_coordinates() -> dict[str, float] | None:
    """从环境变量读取兜底经纬度."""
    lat_raw = os.getenv("SWU_LATITUDE") or os.getenv("SWUDK_LATITUDE")
    lon_raw = os.getenv("SWU_LONGITUDE") or os.getenv("SWUDK_LONGITUDE")
    latitude = _as_coordinate(lat_raw)
    longitude = _as_coordinate(lon_raw)
    if latitude is None or longitude is None:
        return None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None
    return {"latitude": latitude, "longitude": longitude}


def _fallback_coordinates(building: str | None) -> dict[str, float] | None:
    """接口未返回经纬度时, 优先读取环境变量, 其次按签到地点匹配已知校区坐标."""
    env_location = _env_coordinates()
    if env_location is not None:
        return env_location
    if not building:
        return None
    for keyword, coords in _FALLBACK_CAMPUS_COORDINATES:
        if keyword in building:
            return dict(coords)
    return None


def _parse_dormitory_data(dormitory_list: list) -> tuple[dict, str, str]:
    """
    从 getDormitory 返回的 columnList 解析签到数据.
    坐标优先取 prop=qddz, 否则取任意带经纬度的列; 若接口不再返回坐标, 回退到环境变量或已知校区坐标.
    返回: (位置信息, 宿舍楼名, 房间号)
    """
    location = None
    fallback_location = None
    building = None
    room = None
    columns = [item for item in dormitory_list if isinstance(item, dict)]

    for item in columns:
        prop = item.get("prop", "")
        coordinates = _column_coordinates(item)
        if prop == "qddz" and coordinates:
            location = {"latitude": coordinates[0], "longitude": coordinates[1]}
        elif coordinates and fallback_location is None:
            fallback_location = {"latitude": coordinates[0], "longitude": coordinates[1]}
        if prop == "qsqddd":
            building = _column_text(item) or building
        elif prop == "qdbj":
            room = _column_text(item) or room

    if location is None:
        location = fallback_location
    if building is None and len(columns) > 1:
        building = _column_text(columns[1])
    if room is None and len(columns) > 2:
        room = _column_text(columns[2])
    if location is None:
        location = _fallback_coordinates(building)

    if not all([location, building, room]):
        missing = []
        if not location:
            missing.append("经纬度(qddz，可配置 SWU_LATITUDE/SWU_LONGITUDE)")
        if not building:
            missing.append("宿舍楼栋(qsqddd)")
        if not room:
            missing.append("房间号(qdbj)")
        props = [str(item.get("prop") or "-") for item in columns]
        raise ValueError(f"宿舍信息不完整，缺失字段: {', '.join(missing)}；现有列: {', '.join(props)}")

    return location, building, room


def _submit_checkin(ctx: CheckinContext, timeout: int) -> int:
    """
    执行签到请求（使用上下文中已缓存的数据，避免重复调用）
    返回: 1=成功, 4=网络错误
    """
    try:
        # 从上下文获取已缓存的数据
        form_id = ctx.transition["formId"]
        record_id = ctx.transition["id"]

        # 如果宿舍信息未缓存，则获取
        if not ctx.has_dormitory_info():
            dorm_response = get_dormitory(ctx.token, timeout, session=ctx.session)
            data_field = dorm_response.get("data") if isinstance(dorm_response, dict) else None
            if not isinstance(data_field, dict):
                raise ValueError(f"获取宿舍信息异常，返回: {dorm_response}")
            column_list = data_field.get("columnList", [])
            if not column_list:
                raise ValueError(f"获取宿舍信息 columnList 为空，返回: {dorm_response}")
            location, building, room = _parse_dormitory_data(column_list)

            # 缓存到上下文
            ctx.dormitory_data = dorm_response
            ctx.building = building
            ctx.room = room
            ctx.latitude = location["latitude"]
            ctx.longitude = location["longitude"]

        # 如果学号未缓存，则获取
        if not ctx.has_student_id():
            ctx.student_id = get_student_id(ctx.token, timeout, session=ctx.session)

        headers = {"fighter-auth-token": ctx.token, "Content-Type": "application/json;charset=UTF-8"}
        url = "https://of.swu.edu.cn/gateway/fighter-baida/api/form-instance/save"
        params = {"formId": form_id, "isSubmitProcess": False}

        payload = {
            "id": record_id,
            "formId": form_id,
            "tsrq": _beijing_date_str(),
            "xh": ctx.student_id,
            "qdsj": ["21:00", "23:30"],
            "qsqddd": ctx.building,
            "qdbj": ctx.room,
            "qddz": {
                "latitude": ctx.latitude,
                "longitude": ctx.longitude,
                "address": ctx.building,
                "netType": "wifi",
                "operatorType": "unknown",
                "imei": "imei",
                "time": int(time.time() * 1000),
                "provider": "lbs",
                "isFromMock": False,
                "isGpsEnabled": True,
                "isWifiEnabled": True,
                "isMobileEnabled": False,
                "isOffset": True,
                "cityAdCode": "023",
                "districtAdCode": "500153" if "荣昌" in (ctx.building or "") else "500109",
                "isArea": True,
                "tip": "当前在签到范围内",
            },
        }

        response = ctx.session.post(url, headers=headers, params=params, data=json.dumps(payload), timeout=timeout)
        response.raise_for_status()

        res_json = {}
        try:
            res_json = response.json()
        except Exception:
            print("签到接口响应无法解析")
            debug_print(response.text[:200])
        else:
            if isinstance(res_json, dict):
                success = res_json.get("success")
                message = res_json.get("msg") or res_json.get("message")
                print(f"签到接口响应: success={success}, msg={message}")
            else:
                print("签到接口响应: 非对象结果")
            debug_print(res_json)

        if isinstance(res_json, dict) and res_json.get("success") is False:
            return 4

        return 1

    except requests.exceptions.RequestException as e:
        print(f"签到提交网络异常: {e}")
        return 4
    except (KeyError, ValueError, TypeError) as e:
        print(f"签到数据解析异常: {type(e).__name__}: {e}")
        return 4


def check_in(
    username: str | None = None,
    password: str | None = None,
    timeout: int | None = None,
) -> int:
    """
    执行一次宿舍签到。

    参数:
        username: 校园网账号 (学号)。如果为 None，优先从环境变量 SWU_USERNAME 读取，其次 SWUDK_USERNAME
        password: 校园网密码。如果为 None，优先从环境变量 SWU_PASSWORD 读取，其次 SWUDK_PASSWORD
        timeout: 请求超时时间 (秒)，默认读取 SWU_TIMEOUT / SWUDK_TIMEOUT，未配置时为 30 秒

    返回值:
        0: 今日无签到记录
        1: 签到成功
        2: 已签到
        3: 登录失败
        4: 网络错误或数据异常
        5: 请假期间无需签到
    """
    account_username = username or os.getenv("SWU_USERNAME") or os.getenv("SWUDK_USERNAME")
    account_password = password or os.getenv("SWU_PASSWORD") or os.getenv("SWUDK_PASSWORD")
    request_timeout = timeout or _env_int(["SWU_TIMEOUT", "SWUDK_TIMEOUT"], DEFAULT_TIMEOUT)

    if not account_username or not account_password:
        print("错误: 未提供账号或密码，且环境变量中未配置 SWU_USERNAME / SWU_PASSWORD")
        return 3

    try:
        # 创建会话上下文，避免一次 action 中重复调用
        ctx = CheckinContext()

        # 步骤1: 登录获取 token（只调用一次）
        ctx.token = get_token(account_username, account_password, request_timeout, session=ctx.session)
        if not ctx.token:
            return 3

        # 步骤2: 检查请假状态（只调用一次）
        if _check_vacation_enabled(ctx, request_timeout):
            return 5

        # 步骤3: 获取今日签到任务（只调用一次，存入上下文）
        ctx.transition = get_transition_today(ctx.token, request_timeout, session=ctx.session)
        if not ctx.transition:
            return 0

        # 步骤4: 检查是否已签到
        if ctx.transition.get("qdzt") == "已签到":
            return 2

        # 步骤5: 执行签到（使用上下文中已缓存的数据）
        result = _submit_checkin(ctx, request_timeout)
        return result

    except (KeyboardInterrupt, SystemExit):
        raise
    except (requests.exceptions.RequestException, KeyError, ValueError, TypeError, json.JSONDecodeError) as e:
        print(f"签到主流程异常: {type(e).__name__}: {e}")
        return 4
    except Exception as e:
        print(f"签到未知异常: {type(e).__name__}: {e}")
        return 4


def check_in_with_retry(
    username: str | None = None,
    password: str | None = None,
    timeout: int | None = None,
    max_attempts: int | None = None,
    retry_delay: int | None = None,
) -> int:
    """
    执行签到, 瞬时失败自动重试.

    登录失败 (状态 3) 已在 get_token 内重试, 这里不再重复.
    外层重试状态 0 (任务未生成) 和状态 4 (网络或提交失败).

    可通过环境变量覆盖:
        SWU_TIMEOUT / SWUDK_TIMEOUT            单次请求超时秒数, 默认 30
        SWU_MAX_ATTEMPTS / SWUDK_MAX_ATTEMPTS  总尝试次数, 默认 3
        SWU_RETRY_DELAY / SWUDK_RETRY_DELAY    首次重试等待秒数, 之后指数退避, 默认 8
    """
    account_username = username or os.getenv("SWU_USERNAME") or os.getenv("SWUDK_USERNAME")
    account_password = password or os.getenv("SWU_PASSWORD") or os.getenv("SWUDK_PASSWORD")

    if not account_username or not account_password:
        print("错误: 未提供账号或密码，且环境变量中未配置 SWU_USERNAME / SWU_PASSWORD")
        return 3

    request_timeout = timeout or _env_int(["SWU_TIMEOUT", "SWUDK_TIMEOUT"], DEFAULT_TIMEOUT)
    attempts = max_attempts or _env_int(["SWU_MAX_ATTEMPTS", "SWUDK_MAX_ATTEMPTS"], DEFAULT_MAX_ATTEMPTS)
    delay = retry_delay or _env_int(["SWU_RETRY_DELAY", "SWUDK_RETRY_DELAY"], DEFAULT_RETRY_DELAY)
    last_result = 4

    for attempt in range(1, attempts + 1):
        last_result = check_in(account_username, account_password, request_timeout)
        if last_result not in RETRYABLE_STATUS or attempt >= attempts:
            return last_result

        wait = delay * (2 ** (attempt - 1))
        reason = STATUS_MESSAGES.get(last_result, "未知状态")
        print(f"第 {attempt}/{attempts} 次失败（{reason}），{wait} 秒后重试")
        time.sleep(wait)

    return last_result


def main() -> int:
    username = os.getenv("SWU_USERNAME") or os.getenv("SWUDK_USERNAME") or input("校园网账号: ").strip()
    password = os.getenv("SWU_PASSWORD") or os.getenv("SWUDK_PASSWORD") or getpass("校园网密码: ")
    result = check_in_with_retry(username, password)
    print(f"[{result}] {STATUS_MESSAGES.get(result, '未知状态')}")
    return 0 if result in {1, 2} else 1


if __name__ == "__main__":
    raise SystemExit(main())
