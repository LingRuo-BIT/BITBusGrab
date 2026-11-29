# coding=utf-8
"""
    @Author：零 若
    @file： inform.py
    @date：2025/10/30 21:28
    @Python  : 3.10.18
    别放弃，即使前方荆棘成林！
"""

import logging
import queue
import re
import smtplib
import threading
import time
from urllib.parse import parse_qs, urlsplit
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Dict, Any

import requests


logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s: %(message)s'))
    logger.addHandler(handler)
logger.propagate = False

_notification_queue = queue.Queue()


def _notification_worker():
    while True:
        service, title, message = _notification_queue.get()
        started = time.monotonic()
        channel = type(service).__name__
        logger.info("通知开始 channel=%s title=%s", channel, title)
        try:
            success = service.send(title, message)
            logger.log(logging.INFO if success else logging.ERROR,
                       "通知完成 channel=%s success=%s elapsed_ms=%.1f title=%s",
                       channel, bool(success), (time.monotonic() - started) * 1000, title)
        except Exception as e:
            logger.error("后台通知异常 channel=%s error=%s elapsed_ms=%.1f title=%s",
                         channel, type(e).__name__, (time.monotonic() - started) * 1000, title)
        finally:
            _notification_queue.task_done()


for _ in range(2):
    threading.Thread(target=_notification_worker, daemon=True, name="notification-worker").start()


class NotificationService:
    """通知服务基类"""

    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.logger = logging.getLogger(__name__)

    def send(self, title: str, message: str) -> bool:
        """发送通知"""
        raise NotImplementedError


class EmailNotification(NotificationService):
    """邮箱通知服务"""

    def send(self, title: str, message: str) -> bool:
        """
        发送邮件通知
        
        Args:
            title: 邮件标题
            message: 邮件内容
            
        Returns:
            是否发送成功
        """
        try:
            smtp_server = self.config.get('smtp_server', 'smtp.qq.com')
            smtp_port = int(self.config.get('smtp_port', 465))
            sender_email = self.config.get('sender_email', '')
            sender_password = self.config.get('sender_password', '')
            receiver_email = self.config.get('receiver_email', '')

            if not all([smtp_server, sender_email, sender_password, receiver_email]):
                self.logger.error("邮箱配置不完整")
                return False

            # 创建邮件
            msg = MIMEMultipart()
            msg['From'] = Header(f"班车抢票系统 <{sender_email}>")
            msg['To'] = Header(receiver_email)
            msg['Subject'] = Header(title, 'utf-8')

            # 添加HTML内容
            html_content = f"""
            <html>
                <body style="font-family: Arial, sans-serif;">
                    <div style="background-color: #f0f0f0; padding: 20px;">
                        <div style="background-color: white; padding: 20px; border-radius: 10px; box-shadow: 0 2px 4px rgba(0,0,0,0.1);">
                            <h2 style="color: #333; border-bottom: 2px solid #007bff; padding-bottom: 10px;">
                                {title}
                            </h2>
                            <div style="margin-top: 20px; line-height: 1.6; color: #555;">
                                {message.replace(chr(10), '<br>')}
                            </div>
                            <hr style="margin: 20px 0; border: none; border-top: 1px solid #eee;">
                            <p style="color: #999; font-size: 12px; margin-top: 20px;">
                                此邮件由班车抢票系统自动发送，请勿回复。
                            </p>
                        </div>
                    </div>
                </body>
            </html>
            """
            msg.attach(MIMEText(html_content, 'html', 'utf-8'))

            # 发送邮件
            timeout = int(self.config.get('timeout', 5))
            if smtp_port == 465:
                # SSL连接
                server = smtplib.SMTP_SSL(smtp_server, smtp_port, timeout=timeout)
            else:
                # TLS连接
                server = smtplib.SMTP(smtp_server, smtp_port, timeout=timeout)
                server.starttls()

            server.login(sender_email, sender_password)
            server.sendmail(sender_email, [receiver_email], msg.as_string())
            server.quit()

            self.logger.info(f"邮件通知发送成功: {title}")
            return True

        except Exception as e:
            self.logger.error("邮件发送失败 error=%s smtp_code=%s", type(e).__name__, getattr(e, 'smtp_code', None))
            return False


class WeChatWorkNotification(NotificationService):
    """企业微信通知服务"""

    def send(self, title: str, message: str) -> bool:
        """
        发送企业微信通知
        
        Args:
            title: 通知标题
            message: 通知内容
            
        Returns:
            是否发送成功
        """
        try:
            webhook_url = self.config.get('webhook_url', '')

            if not webhook_url:
                self.logger.error("企业微信 Webhook URL 未配置")
                return False

            # 构建消息内容
            content = f"**{title}**\n\n{message}"

            # 发送请求
            data = {
                "msgtype": "markdown",
                "markdown": {
                    "content": content
                }
            }

            response = requests.post(webhook_url, json=data, timeout=5)
            if not 200 <= response.status_code < 300:
                self.logger.error("企业微信通知发送失败 HTTP=%s", response.status_code)
                return False
            try:
                result = response.json()
            except ValueError:
                self.logger.error("企业微信通知发送失败：响应不是合法 JSON HTTP=%s", response.status_code)
                return False
            if not isinstance(result, dict):
                self.logger.error("企业微信通知发送失败：响应格式异常 HTTP=%s", response.status_code)
                return False

            if result.get('errcode') == 0:
                self.logger.info(f"企业微信通知发送成功: {title}")
                return True
            else:
                reason = str(result.get('errmsg', '未提供原因'))
                for secret in [webhook_url] + parse_qs(urlsplit(webhook_url).query).get('key', []):
                    if secret:
                        reason = reason.replace(secret, '[REDACTED]')
                reason = re.sub(r'https?://\S+', '[URL]', reason)
                self.logger.error("企业微信通知发送失败 HTTP=%s errcode=%s reason=%s",
                                  response.status_code, result.get('errcode'), reason[:300])
                return False

        except Exception as e:
            self.logger.error("企业微信通知发送失败 error=%s timeout_s=5", type(e).__name__)
            return False


class NotificationManager:
    """通知管理器"""

    def __init__(self, config: Dict[str, Any]):
        """
        初始化通知管理器
        
        Args:
            config: 配置字典，包含通知方式和各通知服务的配置
        """
        self.config = config
        self.logger = logging.getLogger(__name__)
        self.services = []

        # 根据配置启用通知服务
        enabled_methods = config.get('notification_methods', [])

        if 'email' in enabled_methods:
            email_config = config.get('email_config', {})
            self.services.append(EmailNotification(email_config))

        if 'wechat_work' in enabled_methods:
            wechat_config = config.get('wechat_config', {})
            self.services.append(WeChatWorkNotification(wechat_config))

    def send_notification(self, title: str, message: str):
        """
        发送通知到所有已启用的服务
        
        Args:
            title: 通知标题
            message: 通知内容
        """
        if not self.services:
            self.logger.warning("通知跳过：未启用可用的通知渠道 title=%s", title)
            self.logger.info("[控制台通知] %s: %s", title, message)
            return

        for service in self.services:
            self.logger.info("通知入队 channel=%s title=%s", type(service).__name__, title)
            _notification_queue.put((service, title, message))
