import hashlib
import logging
from datetime import datetime, timezone
from aiohttp import web
from sqlalchemy import select
from config import get_settings
from database import get_session_factory
from models import User

logger = logging.getLogger("karatel.webhook")

_runner: web.AppRunner | None = None

async def handle_robokassa(request: web.Request) -> web.Response:
    """Обработчик ResultURL от Робокассы."""
    try:
        data = await request.post()
        # Поля от Робокассы:
        # OutSum, InvId, SignatureValue
        # Плюс наши кастомные: Shp_role, Shp_user
        out_sum = data.get("OutSum", "")
        inv_id = data.get("InvId", "")
        signature = data.get("SignatureValue", "")
        shp_months = data.get("Shp_months", "1")
        shp_role = data.get("Shp_role", "")
        shp_user = data.get("Shp_user", "")

        cfg = get_settings()
        # Пароль номер 2 для ResultURL! Обязательна сортировка Shp_ (months, role, user)
        check_str = f"{out_sum}:{inv_id}:{cfg.robokassa_pass2}:Shp_months={shp_months}:Shp_role={shp_role}:Shp_user={shp_user}"
        my_sign = hashlib.md5(check_str.encode("utf-8")).hexdigest().upper()

        if my_sign != signature.upper():
            logger.warning(f"Ошибка подписи Робокассы: ожидали {my_sign}, получили {signature}")
            return web.Response(text="Bad signature", status=400)

        # Подпись верна. Выдаем роль и обновляем БД
        user_id = int(shp_user)
        role_label = shp_role.upper() # 'LITE' или 'PRO'

        shp_months = int(shp_months)
        
        from dateutil.relativedelta import relativedelta
        import disnake
        
        bot = request.app["bot"]
        factory = get_session_factory()
        async with factory() as session:
            stmt = select(User).where(User.discord_id == user_id)
            user_res = await session.execute(stmt)
            user = user_res.scalar_one_or_none()
            
            if not user:
                logger.error(f"Юзер {user_id} не найден при оплате.")
                return web.Response(text="OK", status=200) # возвращаем OK чтобы ροбокасса не повторяла запрос
                
            # Подсчет новой даты окончания
            now = datetime.now(timezone.utc)
            if user.subscription_expires_at and user.subscription_expires_at > now:
                new_expiry = user.subscription_expires_at + relativedelta(months=shp_months)
            else:
                new_expiry = now + relativedelta(months=shp_months)
                
            user.subscription_expires_at = new_expiry
            user.role_level = 2 if role_label == "LITE" else 3
            await session.commit()
            
            # Выдача роли в Discord
            guild = bot.get_guild(cfg.allowed_guild_id)
            if guild:
                member = guild.get_member(user_id)
                if not member:
                    try:
                        member = await guild.fetch_member(user_id)
                    except Exception:
                        pass
                        
                if member:
                    # Удаляем старые роли
                    roles_to_remove = []
                    roles_to_add = []
                    
                    if role_label == "LITE":
                        if cfg.role_pro_id: roles_to_remove.append(guild.get_role(cfg.role_pro_id))
                        if cfg.role_lite_id: roles_to_add.append(guild.get_role(cfg.role_lite_id))
                    else: # PRO
                        if cfg.role_lite_id: roles_to_remove.append(guild.get_role(cfg.role_lite_id))
                        if cfg.role_pro_id: roles_to_add.append(guild.get_role(cfg.role_pro_id))
                    
                    roles_to_remove = [r for r in roles_to_remove if r is not None]
                    roles_to_add = [r for r in roles_to_add if r is not None]
                    
                    try:
                        if roles_to_remove:
                            await member.remove_roles(*roles_to_remove)
                        if roles_to_add:
                            await member.add_roles(*roles_to_add)
                        
                        # Отправка уведомления
                        embed = disnake.Embed(
                            title="✅ ПОКУПКА ПОДТВЕРЖДЕНА",
                            description=(
                                f"Вы получили роль: **{role_label}**\n"
                                f"Срок действия: `{new_expiry.strftime('%d.%m.%Y')}`\n\n"
                                "Спасибо за поддержку проекта!"
                            ),
                            color=0x57F287
                        )
                        await member.send(embed=embed)
                    except Exception as e:
                        logger.error(f"Не удалось обновить роли/отправить сообщение юзеру {user_id}: {e}")

        return web.Response(text=f"OK{inv_id}", status=200)

    except Exception as exc:
        logger.error(f"Ошибка webhook Робокассы: {exc}", exc_info=True)
        return web.Response(text="Internal Error", status=500)


async def start_webhook_server(bot) -> None:
    global _runner
    cfg = get_settings()
    app = web.Application()
    app["bot"] = bot
    app.router.add_post('/robokassa', handle_robokassa)
    
    _runner = web.AppRunner(app)
    await _runner.setup()
    site = web.TCPSite(_runner, '0.0.0.0', cfg.webhook_port)
    await site.start()
    logger.info(f"Webhook сервер запущен на порту {cfg.webhook_port}")

async def stop_webhook_server() -> None:
    global _runner
    if _runner:
        await _runner.cleanup()
        logger.info("Webhook сервер остановлен.")
