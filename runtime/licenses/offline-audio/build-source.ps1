#requires -Version 7.2
# Build the standalone x64 decoder only. No downloads, app publish, or packaging.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$W64DevkitBin,
    [Parameter(Mandatory)][string]$PosixToolsBin,
    [ValidateRange(1,32)][int]$Jobs = 8
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$archive = Join-Path $PSScriptRoot 'ffmpeg-8.1.4.tar.xz'
$archiveSha = '8155BDAF6640BFCEC206D543A152832D1737A225EB64EDF7D9E4F912F0F04BAC'
if ((Get-FileHash -LiteralPath $archive).Hash -cne $archiveSha) { throw 'FFmpeg source SHA-256 mismatch.' }
$bin = (Resolve-Path -LiteralPath $W64DevkitBin).Path
$posix = (Resolve-Path -LiteralPath $PosixToolsBin).Path
$shell = Join-Path $posix 'sh.exe'
$gcc = Join-Path $bin 'gcc.exe'
$make = Join-Path $bin 'make.exe'
$tar = (Get-Command tar.exe -CommandType Application | Select-Object -First 1).Source
$scratch = Join-Path ([IO.Path]::GetTempPath()) ('wcr-ffmpeg-' + [guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($scratch)
$configure = @(
    '--arch=x86_64','--target-os=mingw32','--cc=gcc','--disable-everything','--disable-autodetect','--disable-network','--disable-all',
    '--enable-avutil','--enable-avcodec','--enable-avformat','--enable-swresample','--enable-static','--disable-shared',
    '--disable-gpl','--disable-nonfree','--disable-version3','--disable-x86asm','--disable-doc','--disable-debug','--enable-small',
    '--enable-demuxer=aac,ac3,aiff,ape,asf,caf,flac,matroska,mov,mp3,ogg,wav,wv',
    '--enable-decoder=aac,aac_latm,ac3,alac,ape,flac,mp3,mp3float,opus,vorbis,wavpack,wmav1,wmav2,wmapro,wmalossless,pcm_alaw,pcm_mulaw,pcm_s8,pcm_u8,pcm_s16le,pcm_s16be,pcm_s24le,pcm_s24be,pcm_s32le,pcm_s32be,pcm_f32le,pcm_f32be,pcm_f64le,pcm_f64be,adpcm_ima_wav,adpcm_ms',
    '--enable-parser=aac,aac_latm,ac3,flac,mpegaudio,opus,vorbis','--extra-cflags=-ffunction-sections','--extra-ldflags=-Wl,--gc-sections'
)
$priorPath = $env:PATH
Push-Location -LiteralPath $scratch
try {
    $env:PATH = "$bin;$posix;$env:SystemRoot\System32"
    & $gcc --version
    if ($LASTEXITCODE) { throw 'MinGW GCC missing.' }
    if ((& $gcc -dumpmachine) -cne 'x86_64-w64-mingw32' -or (& $gcc -dumpfullversion) -cne '16.2.0') {
        throw 'Expected the pinned x86_64 MinGW GCC 16.2.0 toolchain.'
    }
    & $tar -xf $archive
    if ($LASTEXITCODE) { throw 'FFmpeg source extraction failed.' }
    Set-Location -LiteralPath (Join-Path $scratch 'ffmpeg-8.1.4')
    & $shell -c ('./configure ' + ($configure -join ' '))
    if ($LASTEXITCODE) { throw 'FFmpeg configure failed.' }
    & $make "-j$Jobs" V=1
    if ($LASTEXITCODE) { throw 'FFmpeg build failed.' }
    $object = Join-Path $scratch 'decode-stdin.o'
    $exe = Join-Path $scratch 'wcr-decode.exe'
    & $gcc -I . -std=c17 -Wall -Wextra -Werror -O2 -ffunction-sections -fdata-sections -c (Join-Path $PSScriptRoot 'decode-stdin.c') -o $object
    if ($LASTEXITCODE) { throw 'Decoder adapter compilation failed.' }
    & $gcc -static '-Wl,--gc-sections,--no-insert-timestamp,--dynamicbase,--high-entropy-va,--nxcompat,--disable-auto-import' -s -o $exe $object libavformat/libavformat.a libavcodec/libavcodec.a libswresample/libswresample.a libavutil/libavutil.a -lbcrypt
    if ($LASTEXITCODE) { throw 'Decoder adapter link failed.' }
    Get-FileHash -LiteralPath $exe
}
finally {
    $env:PATH = $priorPath
    Pop-Location
}
