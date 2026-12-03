import importlib

# 导入即完成两件事：向 PromptServer 注册 /findmodels/* 路由、启动模型库链接自检线程。
# 只为副作用而导入，路由处理器不需要导出到包命名空间（显式写 import_module，避免「导入未使用」）。
importlib.import_module(".find_models", __name__)

WEB_DIRECTORY = "./web"
NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}

__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS", "WEB_DIRECTORY"]
