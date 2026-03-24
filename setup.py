from setuptools import setup

setup(
    install_requires=[
        "beets>=1.6.0",
        "plexapi>=4.15.0",
        "pyyaml>=6",
        "python-slugify>=7",
        "py-markdown-table>=1.3.0",
    ],
    platforms="ALL",
    packages=[
        "beetsplug.gdplaylists",
        "beetsplug.gdplaylists.playlists",
    ],
)
