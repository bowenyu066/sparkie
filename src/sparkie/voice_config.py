"""Select the foreground voice and the credentials it actually uses."""
import os
import sys


def voice_configuration():
    provider = os.getenv('SPARKIE_VOICE_PROVIDER') or 'openai'
    if provider == 'tinker':
        return provider, 'deepgram', ('DEEPGRAM_API_KEY', 'TINKER_API_KEY')
    if provider != 'openai':
        raise ValueError('SPARKIE_VOICE_PROVIDER must be openai or tinker')
    stt = os.getenv('SPARKIE_STT') or 'openai'
    if stt not in ('openai', 'deepgram'):
        raise ValueError('SPARKIE_STT must be openai or deepgram')
    return provider, stt, ('OPENAI_API_KEY', 'DEEPGRAM_API_KEY') if stt == 'deepgram' else ('OPENAI_API_KEY',)


def macos_tts_available():
    return sys.platform == 'darwin' and os.access('/usr/bin/say', os.X_OK)
