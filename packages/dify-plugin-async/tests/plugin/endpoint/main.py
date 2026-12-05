import handler

from dify_plugin_async import Plugin

if __name__ == "__main__":
    plugin = Plugin()
    handler.cancel = plugin.cancel
    plugin.run()
