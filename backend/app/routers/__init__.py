"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import container_migration, resource

# 迁移专用路由必须先注册：其固定路径（/api/container-migration/...）如果排在
# 通用 /api/{module}/{entry_id} 后面会被动态路径抢先匹配。
ROUTERS = [container_migration, resource]
