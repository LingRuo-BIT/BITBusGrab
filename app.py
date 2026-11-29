# coding=utf-8
"""
    @Author：零 若
    @file： app.py
    @date：2025/10/29 21:09
    @Python  : 3.10.18
    别放弃，即使前方荆棘成林！
"""

import json
import os

from flask import Flask, render_template, request, jsonify

from api_client import BusAPI
from proxy_capture import ProxyCaptureServer
from task_manager import TaskManager
from seat_layout import SEAT_LAYOUT, DISABLED_SEATS, adjacent_pairs

app = Flask(__name__)
app.secret_key = os.urandom(24)

# 全局代理服务器(单例)
proxy_server = None

# 配置文件路径
DATA_DIR = os.environ.get('BUSGRAB_DATA_DIR', 'data')
os.makedirs(DATA_DIR, exist_ok=True)
CONFIG_FILE = os.path.join(DATA_DIR, 'config.json')
PRIORITIES_FILE = os.path.join(DATA_DIR, 'seat_priorities.json')


def load_config():
    """加载配置"""
    config_path = CONFIG_FILE if os.path.exists(CONFIG_FILE) else 'config.json'
    if os.path.exists(config_path):
        with open(config_path, 'r', encoding='utf-8') as f:
            return json.load(f)
    return {
        'API_HOST': 'hqapp1.bit.edu.cn',
        'API_TOKEN': '',
        'API_TIME': '',
        'USER_ID': ''
    }


def save_config(config):
    """保存配置"""
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(config, f, indent=2, ensure_ascii=False)


task_manager = TaskManager(os.path.join(DATA_DIR, 'tasks.db'), load_config)


def public_config(config, include_secrets=False):
    """仅设置回填返回保存的凭证；其他调用继续隐藏秘密。"""
    result = json.loads(json.dumps(config))
    if not include_secrets:
        result['API_TOKEN'] = ''
        result['API_TIME'] = ''
        result['USER_ID'] = ''
    result['has_api_token'] = bool(config.get('API_TOKEN'))
    result['has_api_time'] = bool(config.get('API_TIME'))
    result['has_user_id'] = bool(config.get('USER_ID'))
    if result.get('email_config'):
        if not include_secrets:
            result['email_config']['sender_password'] = ''
        result['email_config']['has_sender_password'] = bool(config.get('email_config', {}).get('sender_password'))
    if result.get('wechat_config'):
        if not include_secrets:
            result['wechat_config']['webhook_url'] = ''
        result['wechat_config']['has_webhook_url'] = bool(config.get('wechat_config', {}).get('webhook_url'))
    return result


@app.route('/')
def index():
    """主页"""
    return render_template('index.html', seat_layout=SEAT_LAYOUT)


@app.route('/api/search', methods=['POST'])
def search_buses():
    """车辆查询"""
    try:
        data = request.json
        origin = data.get('origin')
        destination = data.get('destination')
        date = data.get('date')

        if not all([origin, destination, date]):
            return jsonify({'success': False, 'error': '缺少必要参数'})

        config = load_config()

        # 验证配置
        if not config.get('API_HOST'):
            return jsonify({'success': False, 'error': '请先在设置中配置 API 地址'})

        if not config.get('API_TOKEN'):
            return jsonify({'success': False, 'error': '请先在设置中配置 API Token'})

        if not config.get('USER_ID'):
            return jsonify({'success': False, 'error': '请先在设置中配置用户ID'})

        # 调用查询接口
        with BusAPI(config) as api:
            buses = api.search_buses(origin, destination, date)

        return jsonify({'success': True, 'data': buses})

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@app.route('/api/seats/<bus_id>')
def get_seats(bus_id):
    """获取座位信息"""
    try:
        date = request.args.get('date')

        if not date:
            return jsonify({'success': False, 'error': '缺少日期参数'})

        config = load_config()

        with BusAPI(config) as api:
            seats_info = api.get_seats(bus_id, date)
        seats_info['adjacent_pairs'] = adjacent_pairs(
            seat['id'] for seat in seats_info.get('seats', []) if seat.get('status') == 'available'
        )

        return jsonify({'success': True, 'data': seats_info})

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@app.route('/api/schedules', methods=['POST'])
@app.route('/api/reserve', methods=['POST'])
def reserve_ticket():
    """预定车票"""
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'success': False, 'error': '请求必须是 JSON 对象'})
        bus_id = data.get('bus_id')
        bus_info = data.get('bus_info', {})
        require_adjacent = data.get('require_adjacent', False)
        target_count = data.get('target_count', 1)
        auto_cancel_excess = data.get('auto_cancel_excess', False)
        seat_priorities = data.get('seat_priorities', {})  # 新增：座位优先级

        recurring = request.path == '/api/schedules'
        if not recurring and not bus_id:
            return jsonify({'success': False, 'error': '缺少班车ID'})

        if 'seat_ids' in data or ('auto_mode' in data and data['auto_mode'] is not True):
            return jsonify({'success': False, 'error': '仅支持自动抢票，不再接受指定座位参数'})
        if type(require_adjacent) is not bool or type(auto_cancel_excess) is not bool:
            return jsonify({'success': False, 'error': '连座和自动取消选项必须是布尔值'})
        if type(target_count) is not int or not 1 <= target_count <= 10:
            return jsonify({'success': False, 'error': '目标数量必须是 1 到 10 之间的整数'})
        if require_adjacent and target_count != 2:
            return jsonify({'success': False, 'error': '双人连座的目标数量必须为 2'})
        if not isinstance(bus_info, dict) or not isinstance(seat_priorities, dict):
            return jsonify({'success': False, 'error': '班车信息或座位优先级参数无效'})
        allowed_seats = {str(seat) for row in SEAT_LAYOUT for seat in row
                         if seat is not None and seat not in DISABLED_SEATS}
        if any(seat not in allowed_seats or type(priority) is not int or priority not in (1, 2, 3)
               for seat, priority in seat_priorities.items()):
            return jsonify({'success': False, 'error': '座位优先级参数无效'})

        config = load_config()

        # 验证配置
        if not config.get('API_HOST') or not config.get('API_TOKEN') or not config.get('USER_ID'):
            return jsonify({'success': False, 'error': '请先完成系统配置'})

        if recurring:
            schedule_id = task_manager.create_schedule(
                bus_info=bus_info, weekdays=data.get('weekdays'), start_date=data.get('start_date'),
                end_date=data.get('end_date'), target_count=target_count, seat_priorities=seat_priorities,
                require_adjacent=require_adjacent, auto_cancel_excess=auto_cancel_excess)
            return jsonify({'success': True, 'schedule_id': schedule_id})

        # 创建抢票任务
        task_id = task_manager.create_task(
            bus_id=bus_id,
            bus_info=bus_info,
            require_adjacent=require_adjacent,
            target_count=target_count,
            config=config,
            seat_priorities=seat_priorities,
            auto_cancel_excess=auto_cancel_excess
        )

        return jsonify({'success': True, 'task_id': task_id})

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@app.route('/api/schedules')
def get_schedules():
    return jsonify({'success': True, 'data': task_manager.get_schedules()})


@app.route('/api/schedules/<schedule_id>/stop', methods=['POST'])
def stop_schedule(schedule_id):
    try:
        task_manager.stop_schedule(schedule_id)
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@app.route('/api/tasks')
def get_tasks():
    """获取任务列表"""
    try:
        tasks = task_manager.get_all_tasks()
        return jsonify({'success': True, 'data': tasks})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@app.route('/api/tasks/<task_id>', methods=['DELETE'])
def delete_task(task_id):
    """删除任务"""
    try:
        task_manager.delete_task(task_id)
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@app.route('/api/tasks/expired', methods=['DELETE'])
def delete_expired_tasks():
    try:
        deleted, deleted_schedules = task_manager.delete_expired_tasks()
        return jsonify({'success': True, 'deleted': deleted, 'deleted_schedules': deleted_schedules})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@app.route('/api/tasks/<task_id>/cancel', methods=['POST'])
def cancel_task(task_id):
    """取消任务"""
    try:
        task_manager.cancel_task(task_id)
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@app.route('/api/tasks/<task_id>/trim', methods=['POST'])
def trim_task_orders(task_id):
    """确认取消本轮识别出的超额待支付订单。"""
    try:
        task_manager.confirm_trim(task_id)
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})


@app.route('/health')
def health():
    return jsonify({'status': 'ok'})


@app.route('/api/config', methods=['GET', 'POST'])
def manage_config():
    """配置管理"""
    if request.method == 'GET':
        config = load_config()
        response = jsonify({'success': True, 'data': public_config(config, include_secrets=True)})
        response.headers['Cache-Control'] = 'no-store'
        return response
    else:
        try:
            config = request.json or {}
            old_config = load_config()
            for key in ('API_TOKEN', 'API_TIME', 'USER_ID'):
                if not config.get(key):
                    config[key] = old_config.get(key, '')
            if config.get('email_config') and not config['email_config'].get('sender_password'):
                config['email_config']['sender_password'] = old_config.get('email_config', {}).get('sender_password', '')
            if config.get('wechat_config') and not config['wechat_config'].get('webhook_url'):
                config['wechat_config']['webhook_url'] = old_config.get('wechat_config', {}).get('webhook_url', '')

            # 验证必要字段
            required_fields = ['API_HOST', 'API_TOKEN', 'API_TIME', 'USER_ID']
            missing_fields = [f for f in required_fields if not config.get(f)]

            if missing_fields:
                return jsonify({
                    'success': False,
                    'error': f'缺少必要配置: {", ".join(missing_fields)}'
                })

            # 验证 API_TOKEN 长度（应为32位）
            if len(config['API_TOKEN'].strip()) != 32:
                return jsonify({'success': False, 'error': 'API Token 必须是32位字符'})

            # 验证 API_TIME 长度（应为13位时间戳）
            if len(config['API_TIME'].strip()) != 13:
                return jsonify({'success': False, 'error': 'API Time 必须是13位时间戳'})

            save_config(config)
            return jsonify({'success': True, 'message': '配置保存成功'})

        except Exception as e:
            return jsonify({'success': False, 'error': str(e)})


@app.route('/api/proxy/start', methods=['POST'])
def start_proxy():
    """启动代理服务器"""
    global proxy_server

    try:
        if proxy_server and proxy_server.is_running:
            return jsonify({
                'success': False,
                'error': '代理服务器已在运行中'
            })

        # 创建并启动代理服务器
        proxy_server = ProxyCaptureServer(host=os.environ.get('BUSGRAB_PROXY_HOST', '127.0.0.1'), port=8888)
        proxy_server.start()

        return jsonify({
            'success': True,
            'message': '代理服务器已启动',
            'local_ip': proxy_server.get_local_ip(),
            'port': proxy_server.port
        })

    except Exception as e:
        return jsonify({
            'success': False,
            'error': f'启动失败: {str(e)}'
        })


@app.route('/api/proxy/stop', methods=['POST'])
def stop_proxy():
    """停止代理服务器"""
    global proxy_server

    try:
        if not proxy_server or not proxy_server.is_running:
            return jsonify({
                'success': False,
                'error': '代理服务器未运行'
            })

        proxy_server.stop()
        proxy_server = None

        return jsonify({
            'success': True,
            'message': '代理服务器已停止'
        })

    except Exception as e:
        return jsonify({
            'success': False,
            'error': f'停止失败: {str(e)}'
        })


@app.route('/api/proxy/status')
def proxy_status():
    """获取代理服务器状态"""
    global proxy_server

    if not proxy_server:
        return jsonify({
            'success': True,
            'is_running': False,
            'credentials': None
        })

    credentials = proxy_server.get_credentials()

    return jsonify({
        'success': True,
        'is_running': proxy_server.is_running,
        'credentials': {key: bool(value) for key, value in credentials.items()},
        'is_complete': proxy_server.is_credentials_complete(),
        'local_ip': proxy_server.get_local_ip() if proxy_server.is_running else None,
        'port': proxy_server.port if proxy_server.is_running else None
    })


@app.route('/api/proxy/apply', methods=['POST'])
def apply_proxy_credentials():
    """应用捕获的凭证到配置"""
    global proxy_server

    try:
        if not proxy_server or not proxy_server.is_credentials_complete():
            return jsonify({
                'success': False,
                'error': '凭证未完整捕获'
            })

        credentials = proxy_server.get_credentials()

        # 加载现有配置
        config = load_config()

        # 更新凭证
        config['API_TOKEN'] = credentials['API_TOKEN']
        config['API_TIME'] = credentials['API_TIME']
        config['USER_ID'] = credentials['USER_ID']

        # 保存配置
        save_config(config)

        return jsonify({
            'success': True,
            'message': '凭证已应用到配置',
            'config': public_config(config)
        })

    except Exception as e:
        return jsonify({
            'success': False,
            'error': f'应用失败: {str(e)}'
        })


@app.route('/api/priorities', methods=['GET', 'POST'])
def manage_priorities():
    """座位优先级管理"""
    if request.method == 'GET':
        # 加载优先级配置
        priorities_path = PRIORITIES_FILE if os.path.exists(PRIORITIES_FILE) else 'seat_priorities.json'
        if os.path.exists(priorities_path):
            with open(priorities_path, 'r', encoding='utf-8') as f:
                priorities = json.load(f)
        else:
            # 默认优先级:所有座位为中等优先级
            priorities = {}
            for i in range(1, 52):
                if i not in [1, 2, 49]:
                    priorities[str(i)] = 2  # 1=高, 2=中, 3=低

        return jsonify({'success': True, 'data': priorities})
    else:
        # 保存优先级配置
        try:
            priorities = request.json

            with open(PRIORITIES_FILE, 'w', encoding='utf-8') as f:
                json.dump(priorities, f, indent=2, ensure_ascii=False)

            return jsonify({'success': True, 'message': '优先级配置保存成功'})
        except Exception as e:
            return jsonify({'success': False, 'error': str(e)})


if __name__ == '__main__':
    app.run(
        debug=False,
        host=os.environ.get('BUSGRAB_HOST', '127.0.0.1'),
        port=int(os.environ.get('BUSGRAB_PORT', '23200'))
    )
