package com.rmlab.field

import android.content.Context
import android.net.Uri
import android.provider.OpenableColumns
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.asRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.UUID
import java.util.concurrent.TimeUnit

data class QueuedUpload(
    val id: String,
    val fileName: String,
    val localPath: String,
    val mimeType: String,
    val note: String,
    val tags: String,
    val capturedTs: Double,
    val latitude: Double?,
    val longitude: Double?,
    val altitudeM: Double?,
    val accuracyM: Float?,
    val createFeature: Boolean,
    val error: String? = null,
)

class UploadQueue(private val context: Context) {
    private val dir = File(context.filesDir, "queue").apply { mkdirs() }
    private val indexFile = File(dir, "queue.json")
    private val client = OkHttpClient.Builder()
        .connectTimeout(12, TimeUnit.SECONDS)
        .writeTimeout(60, TimeUnit.SECONDS)
        .readTimeout(30, TimeUnit.SECONDS)
        .build()

    @Synchronized
    fun list(): List<QueuedUpload> {
        if (!indexFile.isFile) return emptyList()
        return try {
            val arr = JSONArray(indexFile.readText())
            (0 until arr.length()).mapNotNull { i ->
                val o = arr.optJSONObject(i) ?: return@mapNotNull null
                QueuedUpload(
                    id = o.getString("id"),
                    fileName = o.getString("fileName"),
                    localPath = o.getString("localPath"),
                    mimeType = o.optString("mimeType", "image/jpeg"),
                    note = o.optString("note", ""),
                    tags = o.optString("tags", ""),
                    capturedTs = o.optDouble("capturedTs", System.currentTimeMillis() / 1000.0),
                    latitude = if (o.has("latitude") && !o.isNull("latitude")) o.getDouble("latitude") else null,
                    longitude = if (o.has("longitude") && !o.isNull("longitude")) o.getDouble("longitude") else null,
                    altitudeM = if (o.has("altitudeM") && !o.isNull("altitudeM")) o.getDouble("altitudeM") else null,
                    accuracyM = if (o.has("accuracyM") && !o.isNull("accuracyM")) o.getDouble("accuracyM").toFloat() else null,
                    createFeature = o.optBoolean("createFeature", false),
                    error = if (o.has("error") && !o.isNull("error")) o.getString("error") else null,
                )
            }
        } catch (_: Exception) {
            emptyList()
        }
    }

    @Synchronized
    private fun save(items: List<QueuedUpload>) {
        val arr = JSONArray()
        for (it in items) {
            arr.put(
                JSONObject().apply {
                    put("id", it.id)
                    put("fileName", it.fileName)
                    put("localPath", it.localPath)
                    put("mimeType", it.mimeType)
                    put("note", it.note)
                    put("tags", it.tags)
                    put("capturedTs", it.capturedTs)
                    if (it.latitude != null) put("latitude", it.latitude)
                    if (it.longitude != null) put("longitude", it.longitude)
                    if (it.altitudeM != null) put("altitudeM", it.altitudeM)
                    if (it.accuracyM != null) put("accuracyM", it.accuracyM.toDouble())
                    put("createFeature", it.createFeature)
                    if (it.error != null) put("error", it.error)
                }
            )
        }
        dir.mkdirs()
        indexFile.writeText(arr.toString(2))
    }

    suspend fun enqueue(
        uri: Uri,
        note: String,
        tags: String,
        fix: GpsFix?,
        createFeature: Boolean,
    ): QueuedUpload = withContext(Dispatchers.IO) {
        val id = UUID.randomUUID().toString()
        val displayName = queryFileName(uri) ?: "field_${System.currentTimeMillis()}.jpg"
        val mime = context.contentResolver.getType(uri) ?: "image/jpeg"
        val ext = displayName.substringAfterLast('.', "jpg").take(8)
        dir.mkdirs()
        val dest = File(dir, "$id.$ext")
        context.contentResolver.openInputStream(uri)?.use { input ->
            dest.outputStream().use { output -> input.copyTo(output) }
        } ?: error("Could not read selected photo")

        val item = QueuedUpload(
            id = id,
            fileName = displayName,
            localPath = dest.absolutePath,
            mimeType = mime,
            note = note.trim(),
            tags = tags.trim(),
            capturedTs = System.currentTimeMillis() / 1000.0,
            latitude = fix?.latitude,
            longitude = fix?.longitude,
            altitudeM = fix?.altitudeM,
            accuracyM = fix?.accuracyM,
            createFeature = createFeature,
        )
        synchronized(this@UploadQueue) {
            save(list() + item)
        }
        item
    }

    @Synchronized
    fun remove(id: String) {
        val current = list()
        val victim = current.find { it.id == id }
        if (victim != null) {
            File(victim.localPath).delete()
        }
        save(current.filterNot { it.id == id })
    }

    @Synchronized
    private fun setError(id: String, error: String?) {
        val updated = list().map { if (it.id == id) it.copy(error = error) else it }
        save(updated)
    }

    suspend fun uploadOne(baseUrl: String, item: QueuedUpload): Result<String> = withContext(Dispatchers.IO) {
        val file = File(item.localPath)
        if (!file.isFile) {
            remove(item.id)
            return@withContext Result.failure(IllegalStateException("Local file missing; removed from queue"))
        }
        val bodyBuilder = MultipartBody.Builder()
            .setType(MultipartBody.FORM)
            .addFormDataPart(
                "file",
                item.fileName,
                file.asRequestBody(item.mimeType.toMediaTypeOrNull()),
            )
            .addFormDataPart("source", "android")
            .addFormDataPart("captured_ts", item.capturedTs.toString())
        if (item.note.isNotBlank()) bodyBuilder.addFormDataPart("note", item.note)
        if (item.tags.isNotBlank()) bodyBuilder.addFormDataPart("tags", item.tags)
        if (item.latitude != null && item.longitude != null) {
            bodyBuilder.addFormDataPart("latitude", item.latitude.toString())
            bodyBuilder.addFormDataPart("longitude", item.longitude.toString())
            if (item.altitudeM != null) bodyBuilder.addFormDataPart("altitude_m", item.altitudeM.toString())
            if (item.accuracyM != null) bodyBuilder.addFormDataPart("accuracy_m", item.accuracyM.toString())
        }
        if (item.createFeature) bodyBuilder.addFormDataPart("create_feature", "true")

        val url = "${baseUrl.trimEnd('/')}/api/photos"
        val req = Request.Builder().url(url).post(bodyBuilder.build()).build()
        try {
            client.newCall(req).execute().use { resp ->
                val txt = resp.body?.string() ?: ""
                if (!resp.isSuccessful) {
                    val msg = "HTTP ${resp.code}: ${txt.take(180)}"
                    setError(item.id, msg)
                    return@withContext Result.failure(RuntimeException(msg))
                }
                remove(item.id)
                Result.success(txt)
            }
        } catch (exc: Exception) {
            val msg = exc.message ?: exc.javaClass.simpleName
            setError(item.id, msg)
            Result.failure(exc)
        }
    }

    suspend fun syncAll(baseUrl: String): Pair<Int, Int> {
        var ok = 0
        var fail = 0
        for (item in list()) {
            if (uploadOne(baseUrl, item).isSuccess) ok++ else fail++
        }
        return ok to fail
    }

    private fun queryFileName(uri: Uri): String? {
        if (uri.scheme == "file") return uri.lastPathSegment
        return try {
            context.contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)
                ?.use { c -> if (c.moveToFirst()) c.getString(0) else null }
        } catch (_: Exception) {
            null
        }
    }
}
