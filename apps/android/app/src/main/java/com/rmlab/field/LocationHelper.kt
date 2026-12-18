package com.rmlab.field

import android.annotation.SuppressLint
import android.content.Context
import android.net.Uri
import androidx.exifinterface.media.ExifInterface
import com.google.android.gms.location.LocationServices
import com.google.android.gms.location.Priority
import com.google.android.gms.tasks.CancellationTokenSource
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlin.coroutines.resume

data class GpsFix(
    val latitude: Double,
    val longitude: Double,
    val altitudeM: Double? = null,
    val accuracyM: Float? = null,
    val source: String = "gps",
)

object LocationHelper {
    @SuppressLint("MissingPermission")
    suspend fun fetchCurrentLocation(context: Context): GpsFix? {
        val client = LocationServices.getFusedLocationProviderClient(context)
        val current = suspendCancellableCoroutine<GpsFix?> { cont ->
            val cts = CancellationTokenSource()
            cont.invokeOnCancellation { cts.cancel() }
            client.getCurrentLocation(Priority.PRIORITY_HIGH_ACCURACY, cts.token)
                .addOnSuccessListener { loc ->
                    if (cont.isActive) {
                        cont.resume(
                            loc?.let {
                                GpsFix(
                                    latitude = it.latitude,
                                    longitude = it.longitude,
                                    altitudeM = if (it.hasAltitude()) it.altitude else null,
                                    accuracyM = if (it.hasAccuracy()) it.accuracy else null,
                                    source = "fused_gps",
                                )
                            }
                        )
                    }
                }
                .addOnFailureListener {
                    if (cont.isActive) cont.resume(null)
                }
        }
        if (current != null) return current

        return suspendCancellableCoroutine { cont ->
            client.lastLocation
                .addOnSuccessListener { loc ->
                    if (cont.isActive) {
                        cont.resume(
                            loc?.let {
                                GpsFix(
                                    latitude = it.latitude,
                                    longitude = it.longitude,
                                    altitudeM = if (it.hasAltitude()) it.altitude else null,
                                    accuracyM = if (it.hasAccuracy()) it.accuracy else null,
                                    source = "last_known",
                                )
                            }
                        )
                    }
                }
                .addOnFailureListener {
                    if (cont.isActive) cont.resume(null)
                }
        }
    }

    fun readExifLocation(context: Context, uri: Uri): GpsFix? {
        return try {
            context.contentResolver.openInputStream(uri)?.use { stream ->
                val exif = ExifInterface(stream)
                val latLong = exif.latLong ?: return null
                val alt = exif.getAltitude(Double.NaN)
                GpsFix(
                    latitude = latLong[0],
                    longitude = latLong[1],
                    altitudeM = if (alt.isNaN()) null else alt,
                    accuracyM = null,
                    source = "exif",
                )
            }
        } catch (_: Exception) {
            null
        }
    }
}
