package com.eddyizm.tempus.homemusic

import android.util.Log
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.TextView
import android.widget.Toast
import androidx.fragment.app.Fragment
import androidx.media3.common.util.UnstableApi
import com.eddyizm.tempus.R
import com.eddyizm.tempus.ui.activity.MainActivity

/**
 * Главная: «Моя волна» (starts the user's own wave in the app's player, [HubWave]) and «Микс дня».
 */
@androidx.annotation.OptIn(markerClass = [UnstableApi::class])
object HomeMixCards {
    private const val TAG = "HomeMixCards"

    /** The row, or null outside HomeMusic; the fragment puts it above its sections. */
    @JvmStatic
    fun create(fragment: Fragment, parent: ViewGroup): View? {
        if (!HubConfig.isEnabled()) return null
        val root = LayoutInflater.from(parent.context).inflate(R.layout.homemusic_home_mixes, parent, false)
        root.findViewById<View>(R.id.homemusic_wave_card).setOnClickListener {
            (fragment.activity as? MainActivity)?.let { HubWave.start(it, null, null, WaveOrigin.HOME_CARD) }
        }
        root.findViewById<View>(R.id.homemusic_mix_card).setOnClickListener { openMix(fragment, root.tag as? HubMixToday) }
        root.findViewById<View>(R.id.homemusic_mix_play).setOnClickListener { playMix(fragment, (root.tag as? HubMixToday)?.mix, false) }
        root.findViewById<View>(R.id.homemusic_mix_shuffle).setOnClickListener { playMix(fragment, (root.tag as? HubMixToday)?.mix, true) }
        show(root, null)
        return root
    }

    /** Asks the Hub for today's mix (on every return to Главная: it is replaced each morning). */
    @JvmStatic
    fun refresh(fragment: Fragment, root: View?) {
        root ?: return
        HomeMusic.io.execute {
            val today = runCatching { HubClient.mixToday() }.onFailure { Log.w(TAG, "mix: ${it.message}") }.getOrNull()
            HomeMusic.main.post {
                if (fragment.view == null || today == null) return@post
                root.tag = today
                show(root, today)
            }
        }
    }

    private fun show(root: View, today: HubMixToday?) {
        val res = root.resources
        val mix = today?.mix
        root.findViewById<TextView>(R.id.homemusic_mix_title).text = mix?.title?.takeIf { it.isNotBlank() } ?: res.getString(R.string.homemusic_mix_title)
        root.findViewById<TextView>(R.id.homemusic_mix_subtitle).text = subtitle(root, today)
        root.findViewById<View>(R.id.homemusic_mix_play).visibility = if (mix?.tracks.isNullOrEmpty()) View.GONE else View.VISIBLE
        root.findViewById<View>(R.id.homemusic_mix_shuffle).visibility = if (mix?.tracks.orEmpty().size > 1) View.VISIBLE else View.GONE
    }

    private fun subtitle(root: View, today: HubMixToday?): String {
        val res = root.resources
        val mix = today?.mix
        return when {
            today == null -> res.getString(R.string.homemusic_mix_title)
            mix != null -> listOfNotNull(
                res.getString(R.string.homemusic_mix_title).takeIf { mix.title != null },
                res.getQuantityString(R.plurals.homemusic_mix_songs, mix.total, mix.total),
            ).joinToString(" · ")
            today.building -> res.getString(R.string.homemusic_mix_building)
            today.onboarding -> res.getString(R.string.homemusic_mix_onboarding)
            else -> res.getString(R.string.homemusic_mix_none)
        }
    }

    private fun openMix(fragment: Fragment, today: HubMixToday?) {
        val activity = fragment.activity as? MainActivity ?: return
        val mix = today?.mix
        val path = when {
            mix != null -> "/mix/${mix.id}"
            today?.onboarding == true -> "/taste"
            else -> "/"
        }
        HubNavigator.open(activity, path)
    }

    /** ▶: the whole mix in the app's player, catalog tracks not downloaded yet included (`context mix:<id>`). */
    private fun playMix(fragment: Fragment, mix: HubMix?, shuffle: Boolean) {
        val activity = fragment.activity as? MainActivity ?: return
        if (mix == null || mix.tracks.isNullOrEmpty()) {
            Toast.makeText(activity, R.string.homemusic_play_failed, Toast.LENGTH_SHORT).show()
            return
        }
        val tracks = mix.tracks.orEmpty()
        val queue = if (shuffle) tracks.shuffled() else tracks
        HubPlayer.playQueue(activity, queue.map { it.item("mix:${mix.id}") }, 0, "mix_card")
    }
}
