package com.rmlab.field

import android.content.Context
import com.jcraft.jsch.JSch
import com.jcraft.jsch.KeyPair
import java.io.ByteArrayOutputStream
import java.io.File

class SshKeyManager(context: Context) {
    private val dir = File(context.filesDir, "ssh").apply { mkdirs() }
    val privateKeyFile = File(dir, "id_rmlab")
    private val publicKeyFile = File(dir, "id_rmlab.pub")

    fun hasKey(): Boolean = privateKeyFile.isFile && privateKeyFile.length() > 0

    fun publicKey(): String? {
        if (!publicKeyFile.isFile) return null
        return publicKeyFile.readText().trim().ifEmpty { null }
    }

    fun generateKey(comment: String = "rmlab-field"): String {
        val jsch = JSch()
        val kpair = try {
            KeyPair.genKeyPair(jsch, KeyPair.ED25519)
        } catch (_: Throwable) {
            KeyPair.genKeyPair(jsch, KeyPair.ECDSA, 256)
        }
        try {
            dir.mkdirs()
            kpair.writePrivateKey(privateKeyFile.absolutePath)
            privateKeyFile.setReadable(false, false)
            privateKeyFile.setReadable(true, true)
            privateKeyFile.setWritable(false, false)
            privateKeyFile.setWritable(true, true)
            val baos = ByteArrayOutputStream()
            kpair.writePublicKey(baos, comment)
            val pub = baos.toString(Charsets.UTF_8.name()).trim()
            publicKeyFile.writeText(pub + "\n")
            return pub
        } finally {
            kpair.dispose()
        }
    }

    fun deleteKey() {
        privateKeyFile.delete()
        publicKeyFile.delete()
    }
}
