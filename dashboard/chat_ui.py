"""Local, frontend-only chat preview for the optional dashboard."""

import hashlib
import time
from collections.abc import Iterator

import streamlit as st

ChatFile = dict[str, str | bytes]
ChatMessage = dict[str, object]

SUGGESTED_PROMPTS = (
    "Summarize engagement trends",
    "How many participants were present?",
    "What was the average room noise?",
    "Suggest a classroom reset",
)


def _preview_response(
    prompt: str,
    summary: dict[str, object],
    files: list[ChatFile],
    has_audio: bool,
) -> str:
    if has_audio:
        return (
            "I received your voice recording, but speech-to-text is not configured in this "
            "frontend-only preview. You can type or paste a transcript to continue. The audio "
            "stays in this dashboard session and is not sent to a service."
        )
    if files:
        return (
            "Your attachment is available in this conversation, but file analysis is not "
            "connected in this frontend-only preview. No file was sent to an agent or service."
        )

    prompt_text = prompt.casefold()
    if "noise" in prompt_text:
        noise = summary.get("mean_noise_db")
        if isinstance(noise, (int, float)):
            return (
                f"The selected session's mean room noise was {noise:.1f} dBFS. "
                "This is a session-level signal, not a measure of any individual learner."
            )
        return "There is no room-noise measurement available for the selected session."

    if "present" in prompt_text or "attendance" in prompt_text:
        present = summary.get("participants_present")
        detected = summary.get("participants_detected")
        if isinstance(present, int) and isinstance(detected, int):
            return (
                f"{present} of {detected} detected participants met the cumulative presence "
                "threshold for this session. Please review attendance records before using "
                "them officially."
            )
        return "Attendance totals are not available for the selected session."

    if "engagement" in prompt_text or "trend" in prompt_text:
        engagement = summary.get("mean_class_engagement")
        if isinstance(engagement, (int, float)):
            return (
                f"The selected session's mean class engagement was {engagement:.1f}/100. "
                "Use this as a session trend for reflection, not as a grade or individual score."
            )
        return "There is no engagement score available for the selected session."

    return (
        "This is a local UI preview, so there is no connected language model yet. I can show "
        "the selected session's saved attendance and engagement context, but I cannot generate "
        "a new agent analysis. Your message and attachments remain in this dashboard session."
    )


def _stream_words(text: str) -> Iterator[str]:
    words = text.split()
    for index, word in enumerate(words):
        yield word if index == len(words) - 1 else f"{word} "
        time.sleep(0.025)


def _snapshot_file(upload: object) -> ChatFile:
    return {
        "name": str(getattr(upload, "name")),
        "mime_type": str(getattr(upload, "type", None) or "application/octet-stream"),
        "data": getattr(upload, "getvalue")(),
    }


def _render_message_attachments(message: ChatMessage, index: int) -> None:
    files = message.get("files", [])
    if isinstance(files, list):
        for file_index, attachment in enumerate(files):
            if not isinstance(attachment, dict):
                continue
            name = str(attachment.get("name", "Attachment"))
            mime_type = str(attachment.get("mime_type", "application/octet-stream"))
            data = attachment.get("data")
            if not isinstance(data, bytes):
                continue
            if mime_type.startswith("image/"):
                st.image(data, caption=name, width="stretch")
            else:
                st.download_button(
                    f"Download {name}",
                    data=data,
                    file_name=name,
                    mime=mime_type,
                    key=f"chat_attachment_{index}_{file_index}",
                )

    audio = message.get("audio")
    if isinstance(audio, bytes):
        st.audio(audio, format="audio/wav")
        st.warning(
            "Recording ready. Speech-to-text is not connected in this preview; type or paste "
            "a transcript to continue."
        )


def _render_saved_message(message: ChatMessage, index: int) -> None:
    role = str(message.get("role", "assistant"))
    avatar = ":material/person:" if role == "user" else ":material/auto_awesome:"
    with st.chat_message(role, avatar=avatar):
        text = str(message.get("text", ""))
        if text:
            st.markdown(text)
        _render_message_attachments(message, index)


def _render_new_turn(
    text: str,
    files: list[ChatFile],
    audio: bytes | None,
    summary: dict[str, object],
) -> None:
    user_message: ChatMessage = {
        "role": "user",
        "text": text or ("Voice message" if audio else ""),
        "files": files,
        "audio": audio,
    }
    _render_saved_message(user_message, len(st.session_state["chat_messages"]))

    response = _preview_response(text, summary, files, audio is not None)
    with st.chat_message("assistant", avatar=":material/auto_awesome:"):
        thinking = st.empty()
        thinking.info("Agent is thinking…")
        streamed_response = st.write_stream(_stream_words(response))
        thinking.empty()

    st.session_state["chat_messages"].extend(
        [user_message, {"role": "assistant", "text": streamed_response}]
    )


def render_chat_page(summary: dict[str, object]) -> None:
    with st.container(key="chat_screen"):
        with st.container(key="chat_welcome", border=True):
            st.caption("SESSION-AWARE COPILOT · LOCAL PREVIEW")
            st.header("Make sense of your classroom session.")
            st.write(
                "Ask about saved attendance and engagement signals. This preview does not "
                "connect to an AI service or analyze uploaded files."
            )
        st.caption(
            "Private by design: messages, recordings, and attachments stay in this dashboard "
            "session. No language model or speech-to-text service is connected."
        )

        messages = st.session_state.setdefault("chat_messages", [])
        pending_prompt = st.session_state.pop("chat_pending_prompt", None)
        if not messages and pending_prompt is None:
            st.header("Start with a session question")
            prompt_columns = st.columns(2)
            for index, prompt in enumerate(SUGGESTED_PROMPTS):
                if prompt_columns[index % 2].button(
                    prompt,
                    key=f"chat_suggestion_{index}",
                    width="stretch",
                ):
                    st.session_state["chat_pending_prompt"] = prompt
                    st.rerun()

        for index, message in enumerate(messages):
            _render_saved_message(message, index)

        with st.container(border=True):
            st.header("Add an attachment or voice message")
            uploads = st.file_uploader(
                "Images and files",
                type=["png", "jpg", "jpeg", "webp", "gif", "pdf", "txt", "md", "csv", "json"],
                accept_multiple_files=True,
                key="chat_file_uploads",
                help="Attachments are kept in this dashboard session and are not sent to a service.",
            )
            attached_hashes = set(st.session_state.get("chat_attached_upload_hashes", []))
            pending_files: list[ChatFile] = []
            upload_hashes: list[str] = []
            for upload in uploads or []:
                attachment = _snapshot_file(upload)
                data = attachment["data"]
                if not isinstance(data, bytes):
                    continue
                digest = hashlib.sha256(data).hexdigest()
                upload_hashes.append(digest)
                if digest not in attached_hashes:
                    pending_files.append(attachment)
                    if str(attachment["mime_type"]).startswith("image/"):
                        st.image(data, caption=str(attachment["name"]), width=220)
                    else:
                        st.caption(
                            f"File ready: {attachment['name']} · {len(data):,} bytes"
                        )
                else:
                    st.caption(f"Already attached: {attachment['name']}")
            if not uploads:
                st.session_state["chat_attached_upload_hashes"] = []

            voice_recording = st.audio_input(
                "Record a voice message",
                sample_rate=16000,
                key="chat_audio_input",
                help="Voice recordings stay in this local dashboard session.",
            )
            if voice_recording is None:
                st.caption("Voice input idle. Select the microphone to record.")
            else:
                voice_bytes = voice_recording.getvalue()
                st.audio(voice_bytes, format="audio/wav")
                voice_hash = hashlib.sha256(voice_bytes).hexdigest()

        submission = st.chat_input(
            "Ask about this session…",
            key="chat_composer",
            max_upload_size=20,
        )

        if pending_prompt is not None:
            _render_new_turn(str(pending_prompt), pending_files, None, summary)
            st.session_state["chat_attached_upload_hashes"] = upload_hashes
        elif submission is not None:
            _render_new_turn(
                str(submission),
                pending_files,
                None,
                summary,
            )
            st.session_state["chat_attached_upload_hashes"] = upload_hashes
        elif voice_recording is not None and st.session_state.get("chat_last_audio_hash") != voice_hash:
            st.session_state["chat_last_audio_hash"] = voice_hash
            _render_new_turn("", pending_files, voice_bytes, summary)
            st.session_state["chat_attached_upload_hashes"] = upload_hashes
