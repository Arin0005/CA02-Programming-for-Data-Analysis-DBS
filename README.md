# Irish Rail – Train Delay and Weather Analysis

**Module:** Programming for Data Analysis (B9AI001)  
**Programme:** MSc Artificial Intelligence  
**Institution:** Dublin Business School

## Project Overview

A data acquisition and preprocessing project combining Irish Rail train movements with Open-Meteo weather data to investigate relationships between weather conditions and train delays.

## Repository Branches

| Branch | Description | Status |
|---|---|---|
| `main` | Original data collection and CSV-based implementation | Initial implementation |
| `new-main` | Revised data collection approach | Inactive |
| `oracle-integration` | Final ETL pipeline, Oracle database integration, exploratory data analysis and Streamlit dashboard | Current implementation |

**The final project is available in the [oracle-integration branch](https://github.com/Arin0005/CA02-Programming-for-Data-Analysis-DBS/tree/oracle-integration).**

## Final Implementation

- Historical train movements and weather acquisition.
- Data cleaning, transformation and validation.
- Oracle relational database integration.
- Six months of historical data covering eight selected train codes.
- 1,295 accepted train services and 41,112 movement records.
- Exploratory data analysis using Google Colab.
- Interactive Streamlit dashboard with live train tracking and weather forecasts.

## Project Documentation

- [Notion Documentation](https://app.notion.com/p/Programming-for-Data-Analysis-41ef32159da78016a847cada8b2cccc1)
- [Data Acquisition Colab](https://colab.research.google.com/drive/1cB_IPhESk_9IlUVRD7zJFHx4C7iQFpWY?usp=sharing)
- [Train Testing Colab](https://colab.research.google.com/drive/1QiiPVfWiCA_MS_K5rGK49TZ2OXo87pDD?usp=sharing)
- [Visualisation Colab](https://colab.research.google.com/drive/1uK90wEKSwWnDB58BNjt1PBUtKwwygT3u?usp=sharing)

## AI Attribution and Individual Contribution

The code across this project was generated using ChatGPT and Claude.

My contribution involved defining the requirements, selecting data sources, making system design decisions, testing the implementations, investigating data quality issues and analysing the results.

AI usage is identified through code comments, Git commit messages and conversation links in the project documentation.

## Data Sources

- [Irish Rail Realtime API](https://api.irishrail.ie/realtime/)
- [Open-Meteo](https://open-meteo.com/)
