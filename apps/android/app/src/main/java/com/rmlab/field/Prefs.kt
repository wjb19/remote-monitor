package com.rmlab.field

import android.content.Context

class Prefs(context: Context) {
    private val sp = context.getSharedPreferences("rmlab_field_prefs", Context.MODE_PRIVATE)

    var lanUrl: String
        get() = sp.getString("lan_url", "http://192.168.1.12:8080") ?: "http://192.168.1.12:8080"
        set(v) = sp.edit().putString("lan_url", v.trim().trimEnd('/')).apply()

    var sshHost: String
        get() = sp.getString("ssh_host", "") ?: ""
        set(v) = sp.edit().putString("ssh_host", v.trim()).apply()

    var sshPort: Int
        get() = sp.getInt("ssh_port", 22)
        set(v) = sp.edit().putInt("ssh_port", v.coerceIn(1, 65535)).apply()

    var sshUser: String
        get() = sp.getString("ssh_user", "rmlab-tunnel") ?: "rmlab-tunnel"
        set(v) = sp.edit().putString("ssh_user", v.trim()).apply()

    var localPort: Int
        get() = sp.getInt("local_port", 18080)
        set(v) = sp.edit().putInt("local_port", v.coerceIn(1024, 65535)).apply()

    var remotePort: Int
        get() = sp.getInt("remote_port", 8080)
        set(v) = sp.edit().putInt("remote_port", v.coerceIn(1, 65535)).apply()

    var useTunnel: Boolean
        get() = sp.getBoolean("use_tunnel", false)
        set(v) = sp.edit().putBoolean("use_tunnel", v).apply()

    var pinnedHostKey: String?
        get() = sp.getString("pinned_host_key", null)
        set(v) {
            if (v.isNullOrBlank()) sp.edit().remove("pinned_host_key").apply()
            else sp.edit().putString("pinned_host_key", v.trim()).apply()
        }

    fun tunnelUrl(): String = "http://127.0.0.1:$localPort"

    fun activeBaseUrl(tunnelConnected: Boolean): String {
        return if (tunnelConnected || useTunnel) tunnelUrl() else lanUrl
    }
}
