import actions

from dify_plugin_async import Plugin

if __name__ == "__main__":
    plugin = Plugin()
    actions.cancel_request = plugin.cancel
    plugin.run()
