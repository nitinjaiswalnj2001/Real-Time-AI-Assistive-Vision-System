"""Launcher for Real-Time AI Assistive Vision System.

The full UI is Jupyter-widget based. For best results, run:

    jupyter notebook notebooks/assistive_vision_demo.ipynb

This launcher verifies that the project imports successfully and gives the
recommended command.
"""

from src.assistive_vision_app import launch

if __name__ == "__main__":
    print("Real-Time AI Assistive Vision System is a Jupyter-widget prototype.")
    print("Recommended command:")
    print("  jupyter notebook notebooks/assistive_vision_demo.ipynb")
    print()
    print("In a notebook cell, run:")
    print("  from src.assistive_vision_app import launch")
    print("  app = launch()")
