import ee
import folium
import pandas as pd
import streamlit as st

from datetime import date, timedelta
from pathlib import Path
from pyproj import CRS, Transformer
from streamlit_folium import folium_static

from gee_auth import init_ee
from gee_workflow import (
    PRECIPITATION_DATASETS,
    fetch_precipitation,
    load_aoi_data,
    prepare_aoi_data,
)
from survey_storage import save_survey_response


def render_analysis() -> None:
    st.header("Define the Area-of-Interest")
    data_source = st.radio(
        "Choose an AOI source",
        ("Sample points CSV", "Google Sheet", "Upload CSV"),
        horizontal=True,
    )
    uploaded_file = None
    sheet_id = ""
    sheet_name = "Sarno_Events"
    if data_source == "Sample points CSV":
        st.caption("Use the included Manila, Bangkok, and Santiago sample points.")
    elif data_source == "Google Sheet":
        sheet_id = st.text_input(
            "Google Sheet URL or ID",
            value="1sMJMJD3xOFdhyi2du6cyQdkJ6mooFLCmcsyu6_IAt_o",
        )
        sheet_name = st.text_input("Worksheet name", value=sheet_name)
        st.caption("The worksheet must be publicly readable to load it by URL.")
    else:
        uploaded_file = st.file_uploader("AOI CSV", type="csv")

    st.caption(
        "Required columns: `AOI`, `Center_LONG`, and `Center_LAT`. "
        "`Event_Number` is optional."
    )

    if data_source == "Sample points CSV":
        try:
            csv_path = Path(__file__).with_name("hypothetical_points.csv")
            raw_data = pd.read_csv(csv_path)
            aoi_data, skipped = prepare_aoi_data(raw_data)
            st.session_state["aoi_data"] = aoi_data
            st.session_state["aoi_skipped"] = skipped
            st.session_state["aoi_source"] = data_source
        except Exception as error:
            st.session_state.pop("aoi_data", None)
            st.session_state.pop("aoi_source", None)
            st.error(f"Could not load AOIs: {error}")
    elif st.button("Load AOIs"):
        try:
            raw_data = load_aoi_data(uploaded_file, sheet_id, sheet_name)
            aoi_data, skipped = prepare_aoi_data(raw_data)
            st.session_state["aoi_data"] = aoi_data
            st.session_state["aoi_skipped"] = skipped
            st.session_state["aoi_source"] = data_source
        except Exception as error:
            st.session_state.pop("aoi_data", None)
            st.session_state.pop("aoi_source", None)
            st.error(f"Could not load AOIs: {error}")

    aoi_data = (
        st.session_state.get("aoi_data")
        if st.session_state.get("aoi_source") == data_source
        else None
    )
    if aoi_data is not None:
        if st.session_state.get("aoi_skipped", 0):
            st.warning(
                f"Skipped {st.session_state['aoi_skipped']} row(s) with missing or invalid "
                "AOI names or coordinates."
            )
        st.dataframe(aoi_data, use_container_width=True)
        if {"City", "Point_ID"}.issubset(aoi_data.columns):
            city_options = aoi_data["City"].dropna().astype(str).unique().tolist()
            if city_options:
                selected_city = st.selectbox("1. City", options=city_options)
                city_data = aoi_data[aoi_data["City"].astype(str) == selected_city]
                point_options = city_data["Point_ID"].dropna().unique().tolist()
                if point_options:
                    selected_point_id = st.selectbox(
                        "2. Point ID",
                        options=point_options,
                    )
                    selected_data = city_data[
                        city_data["Point_ID"] == selected_point_id
                    ]
                    selected_point = selected_data.iloc[0]
                    st.write(
                        "Selected coordinates: "
                        f"latitude: {selected_point['Center_LAT']}, "
                        f"longitude: {selected_point['Center_LONG']}"
                    )
                else:
                    selected_data = aoi_data.iloc[0:0]
            else:
                selected_data = aoi_data.iloc[0:0]
        else:
            selected_aois = st.multiselect(
                "AOIs to query",
                options=aoi_data["AOI"].tolist(),
                default=aoi_data["AOI"].tolist(),
            )
            selected_data = aoi_data[aoi_data["AOI"].isin(selected_aois)]

        st.header("Precipitation query")
        timescale = st.selectbox("Timescale", tuple(PRECIPITATION_DATASETS))
        default_days = PRECIPITATION_DATASETS[timescale]["default_days"]
        today = date.today()
        start_date = st.date_input(
            "Start date (inclusive)",
            value=today - timedelta(days=default_days - 1),
        )
        end_date = st.date_input("End date (exclusive)", value=today + timedelta(days=1))

        if st.button("Run precipitation query", type="primary"):
            project_id = st.session_state.get("gee_project_id")
            if not project_id:
                st.error("Connect to an Earth Engine project in the sidebar before querying.")
            elif start_date >= end_date:
                st.error("The start date must be earlier than the exclusive end date.")
            elif selected_data.empty:
                st.error("Select at least one point or AOI.")
            else:
                all_results = []
                errors = []
                progress = st.progress(0)
                with st.spinner("Retrieving ERA5-Land precipitation from Earth Engine..."):
                    for index, (_, row) in enumerate(selected_data.iterrows(), start=1):
                        try:
                            result = fetch_precipitation(row, timescale, start_date, end_date)
                            if not result.empty:
                                all_results.append(result)
                        except Exception as error:
                            errors.append(f"{row['AOI']}: {error}")
                        progress.progress(index / len(selected_data))

                for error in errors:
                    st.error(f"Could not retrieve data for {error}")

                if all_results:
                    combined = pd.concat(all_results, ignore_index=True)
                    combined = combined.sort_values(["AOI", "timestamp"])
                    st.session_state["precipitation_results"] = combined
                else:
                    st.session_state.pop("precipitation_results", None)
                    if not errors:
                        st.warning("No precipitation records were returned for this period.")

    results = st.session_state.get("precipitation_results")
    if results is not None:
        st.header("Results")
        chart_data = results.pivot_table(
            index="timestamp",
            columns="AOI",
            values="precipitation",
            aggfunc="mean",
        )
        st.line_chart(chart_data, y_label="Precipitation (m)")

        valid_results = results.dropna(subset=["precipitation"])
        if not valid_results.empty:
            peak_indices = valid_results.groupby("AOI")["precipitation"].idxmax()
            peaks = valid_results.loc[
                peak_indices, ["AOI", "timestamp", "precipitation"]
            ].sort_values("AOI")
            peaks = peaks.rename(
                columns={
                    "timestamp": "Peak date",
                    "precipitation": "Maximum precipitation (m)",
                }
            )
            st.subheader("Maximum precipitation by AOI")
            st.dataframe(peaks, use_container_width=True)

        st.subheader("Time series data")
        st.dataframe(results, use_container_width=True)
        st.download_button(
            "Download precipitation CSV",
            data=results.to_csv(index=False).encode("utf-8"),
            file_name=f"{timescale.lower()}_precipitation_data.csv",
            mime="text/csv",
        )


def render_survey() -> None:
    st.header("Share your feedback")
    st.write(
        "Your response helps us improve the precipitation analysis and related tools. "
        "Do not include sensitive or identifying information in your comments."
    )

    with st.form("workflow_feedback"):
        role = st.selectbox(
            "Which best describes your role?",
            ("Community member", "Researcher", "Practitioner", "Other", "Prefer not to say"),
        )
        usefulness = st.slider(
            "How useful was this workflow for your work?",
            min_value=1,
            max_value=5,
            value=3,
            help="1 = not useful, 5 = very useful",
        )
        actionable = st.radio(
            "Were the results actionable?",
            ("Yes", "Partly", "No", "I did not run an analysis"),
        )
        comments = st.text_area(
            "What worked well, or what should we improve?",
            max_chars=2000,
        )
        submitted = st.form_submit_button("Submit feedback")

    if submitted:
        try:
            response_id = save_survey_response(
                role=role,
                usefulness=usefulness,
                actionable=actionable,
                comments=comments,
            )
        except Exception as error:
            st.error(f"Could not save your response: {error}")
        else:
            st.success(f"Thank you. Your feedback was saved (response {response_id}).")
            st.caption(
                "Responses are stored in the app's local SQLite database. "
                "For a multi-instance or ephemeral deployment, configure shared persistent storage."
            )


def generate_aoi_square(lat, lon, extent):

    """
    Generate a square AOI around a center coordinate.

    Parameters
    ----------
    lat : float
        Center latitude in decimal degrees.

    lon : float
        Center longitude in decimal degrees.

    extent : float
        Distance from center to each square side in meters.

    Returns
    -------
    dict
        AOI center, extent, and four corner coordinates.
    """

    # Define geographic coordinate system
    wgs84 = CRS.from_epsg(4326)

    # Define local projection centered on AOI
    local_crs = CRS.from_proj4(
        f"+proj=aeqd +lat_0={lat} +lon_0={lon} "
        "+datum=WGS84 +units=m +no_defs"
    )

    # Convert local meter coordinates back to longitude/latitude
    transformer = Transformer.from_crs(
        local_crs,
        wgs84,
        always_xy=True
    )

    # Square points in local projected coordinates
    local_points = {
        "AOI_p1": (-extent, extent),   # Upper left
        "AOI_p2": (extent, extent),    # Upper right
        "AOI_p3": (extent, -extent),   # Lower right
        "AOI_p4": (-extent, -extent)   # Lower left
    }

    # Transform coordinates to WGS84
    coordinates = {}

    for point_name, (x, y) in local_points.items():

        longitude, latitude = transformer.transform(x, y)

        coordinates[point_name] = {
            "lat": latitude,
            "lon": longitude
        }

    return {
        "AOI_cen": {
            "lat": lat,
            "lon": lon
        },
        "AOI_extent": extent,
        **coordinates
    }

def get_sentinel2_image(
    aoi_geometry,
    start_date,
    end_date,
    cloud_cover
):

    """
    Retrieve Sentinel-2 Level-2A imagery from Earth Engine.
    """

    collection = (
        ee.ImageCollection("COPERNICUS/S2_SR_HARMONIZED")
        .filterBounds(aoi_geometry)
        .filterDate(
            str(start_date),
            str(end_date + timedelta(days=1))
        )
        .filter(
            ee.Filter.lte(
                "CLOUDY_PIXEL_PERCENTAGE",
                cloud_cover
            )
        )
    )

    # Check imagery availability
    image_count = collection.size().getInfo()

    if image_count == 0:
        return None, 0

    # Mask cloud and shadow pixels using SCL
    def mask_clouds(image):

        scl = image.select("SCL")

        mask = (
            scl.neq(3)   # Cloud shadow
            .And(scl.neq(8))   # Medium probability cloud
            .And(scl.neq(9))   # High probability cloud
            .And(scl.neq(10))  # Cirrus
            .And(scl.neq(11))  # Snow / ice
        )

        return image.updateMask(mask)

    collection = collection.map(mask_clouds)

    # Median composite of available observations
    image = collection.median().clip(aoi_geometry)

    return image, image_count


def calculate_satellite_indices(image):

    # Sentinel-2 reflectance bands
    blue = image.select("B2")
    green = image.select("B3")
    red = image.select("B4")
    red_edge = image.select("B5")
    nir = image.select("B8")
    swir = image.select("B11")

    ndvi = image.normalizedDifference(
        ["B8", "B4"]
    ).rename("NDVI")

    ndwi = image.normalizedDifference(
        ["B3", "B8"]
    ).rename("NDWI")

    mndwi = image.normalizedDifference(
        ["B3", "B11"]
    ).rename("MNDWI")

    ndti = image.normalizedDifference(
        ["B4", "B3"]
    ).rename("NDTI")

    ndci = image.normalizedDifference(
        ["B5", "B4"]
    ).rename("NDCI")

    return {
        "RGB": image,
        "NDVI": ndvi,
        "NDWI": ndwi,
        "MNDWI": mndwi,
        "NDTI": ndti,
        "NDCI": ndci
    }

def get_landsat_lst(
    aoi_geometry,
    start_date,
    end_date
):

    """
    Retrieve Landsat 8/9 land surface temperature.
    Output temperature in Celsius.
    """

    landsat8 = ee.ImageCollection(
        "LANDSAT/LC08/C02/T1_L2"
    )

    landsat9 = ee.ImageCollection(
        "LANDSAT/LC09/C02/T1_L2"
    )

    collection = (
        landsat8.merge(landsat9)
        .filterBounds(aoi_geometry)
        .filterDate(
            str(start_date),
            str(end_date + timedelta(days=1))
        )
        .filter(
            ee.Filter.eq("PROCESSING_LEVEL", "L2SP")
        )
    )

    image_count = collection.size().getInfo()

    if image_count == 0:
        return None, 0

    def calculate_lst(image):

        qa = image.select("QA_PIXEL")

        clear = (
            qa.bitwiseAnd(1 << 0).eq(0)
            .And(qa.bitwiseAnd(1 << 1).eq(0))
            .And(qa.bitwiseAnd(1 << 2).eq(0))
            .And(qa.bitwiseAnd(1 << 3).eq(0))
            .And(qa.bitwiseAnd(1 << 4).eq(0))
            .And(qa.bitwiseAnd(1 << 5).eq(0))
        )

        lst = (
            image.select("ST_B10")
            .multiply(0.00341802)
            .add(149.0)
            .subtract(273.15)
            .rename("LST")
        )

        return lst.updateMask(clear)

    lst_collection = collection.map(calculate_lst)

    lst_image = lst_collection.median().clip(aoi_geometry)

    return lst_image, image_count


def get_noaa_sst(
    aoi_geometry,
    start_date,
    end_date
):

    """
    Retrieve NOAA sea surface temperature.
    Output temperature in Celsius.
    """

    collection = (
        ee.ImageCollection("NOAA/CDR/OISST/V2_1")
        .filterBounds(aoi_geometry)
        .filterDate(
            str(start_date),
            str(end_date + timedelta(days=1))
        )
        .select("sst")
    )

    image_count = collection.size().getInfo()

    if image_count == 0:
        return None, 0

    sst_image = (
        collection.mean()
        .multiply(0.01)
        .rename("SST")
        .clip(aoi_geometry)
    )

    return sst_image, image_count



def render_other_investigation():

    st.header("🔎 Other Investigations")

    st.write("Let's start the investigation")

    # ==============================================
    # SECTION 1: AREA OF INTEREST
    # ==============================================

    st.divider()

    st.subheader("1. Area of Interest")

    st.write(
        "Define the center coordinates and the extent "
        "of your investigation area."
    )

    col1, col2 = st.columns(2)

    with col1:

        latitude = st.number_input(
            "Center latitude",
            min_value=-90.0,
            max_value=90.0,
            value=12.437675, 
            format="%.6f",
            key="other_latitude"
        )

    with col2:

        longitude = st.number_input(
            "Center longitude",
            min_value=-180.0,
            max_value=180.0,
            value=122.580480,
            format="%.6f",
            key="other_longitude"
        )

    extent = st.number_input(
        "Extent from center (meters)",
        min_value=10.0,
        max_value=100000.0,
        value=1000.0,
        step=1000.0,
        key="other_extent"
    )

    # Save center and extent
    st.session_state["AOI_cen"] = {
        "lat": latitude,
        "lon": longitude
    }

    st.session_state["AOI_extent"] = extent

    # Generate AOI
    aoi_data = generate_aoi_square(
        latitude,
        longitude,
        extent
    )

    # Save corner coordinates in session state
    for point in [
        "AOI_p1",
        "AOI_p2",
        "AOI_p3",
        "AOI_p4"
    ]:

        st.session_state[point] = aoi_data[point]

    # Create coordinate table
    coordinate_rows = []

    for point in [
        "AOI_p1",
        "AOI_p2",
        "AOI_p3",
        "AOI_p4"
    ]:

        coordinate_rows.append({
            "Point": point,
            "Latitude": aoi_data[point]["lat"],
            "Longitude": aoi_data[point]["lon"]
        })

    coordinates_df = pd.DataFrame(coordinate_rows)

    st.success("AOI successfully generated.")

    st.write("**AOI corner coordinates**")

    st.dataframe(
        coordinates_df,
        use_container_width=True,
        hide_index=True
    )

    st.caption(
        f"Square dimensions: {extent * 2:.0f} m × "
        f"{extent * 2:.0f} m"
    )

    # Create polygon coordinates
    polygon_coordinates = [
        [
            aoi_data[point]["lon"],
            aoi_data[point]["lat"]
        ]
        for point in [
            "AOI_p1",
            "AOI_p2",
            "AOI_p3",
            "AOI_p4"
        ]
    ]

    # Close polygon
    polygon_coordinates.append(
        polygon_coordinates[0]
    )

    # Create Earth Engine geometry
    aoi_geometry = ee.Geometry.Polygon(
        [polygon_coordinates],
        geodesic=False
    )

    # ==============================================
    # SECTION 2: SATELLITE DATA VIEWER
    # ==============================================

    st.divider()

    st.subheader("2. Satellite Data Viewer")

    st.write(
        "Explore Copernicus Sentinel-2 Level-2A "
        "satellite imagery for your selected AOI."
    )

    st.caption(
        "Satellite source: Sentinel-2A / Sentinel-2B "
        "Level-2A Surface Reflectance"
    )

    # Date inputs
    col1, col2 = st.columns(2)

    with col1:

        start_date = st.date_input(
            "Start date",
            value=date.today() - timedelta(days=60),
            key="other_satellite_start"
        )

    with col2:

        end_date = st.date_input(
            "End date",
            value=date.today(),
            key="other_satellite_end"
        )

    # Cloud cover
    cloud_cover = st.slider(
        "Maximum scene cloud cover (%)",
        min_value=0,
        max_value=100,
        value=20,
        step=5
    )


    # Layer selection
    selected_layers = st.multiselect(
    "Select satellite layers",
    options=[
        "RGB",
        "NDVI",
        "NDWI",
        "MNDWI",
        "NDTI",
        "NDCI",
        "LST",
        "SST"
    ],
    default=["RGB"],
    help="Select multiple layers for visual comparison."
)

    st.caption(
        "RGB: natural color imagery | "
        "NDVI: vegetation index"
    )

    # ==============================================
    # MAP GENERATION
    # ==============================================

    SATELLITE_VIS = {

    "RGB": {
        "bands": ["B4", "B3", "B2"],
        "min": 0,
        "max": 3000
    },

    "NDVI": {
        "min": -1,
        "max": 1,
        "palette": ["brown", "yellow", "green"]
    },

    "NDWI": {
        "min": -1,
        "max": 1,
        "palette": ["brown", "white", "blue"]
    },

    "MNDWI": {
        "min": -1,
        "max": 1,
        "palette": ["brown", "white", "blue"]
    },

    "NDTI": {
        "min": -1,
        "max": 1,
        "palette": ["blue", "white", "red"]
    },

    "NDCI": {
        "min": -1,
        "max": 1,
        "palette": ["blue", "yellow", "red"]
    },

    "LST": {
        "min": 15,
        "max": 45,
        "palette": ["blue", "cyan", "green", "yellow", "orange", "red"]
    },

    "SST": {
        "min": 15,
        "max": 35,
        "palette": ["darkblue", "blue", "cyan", "yellow", "orange", "red"]
    }
}

    
    # ==============================================
    # SATELLITE PREVIEW TEST
    # ==============================================

    if st.button("Test satellite preview"):

        if start_date > end_date:

            st.error("Invalid date range.")

        else:

            with st.spinner(
                "Preparing satellite preview..."
            ):

                try:

                    image, image_count = get_sentinel2_image(
                        aoi_geometry,
                        start_date,
                        end_date,
                        cloud_cover
                    )

                    if image is None:

                        st.warning(
                            "No Sentinel-2 imagery available."
                        )

                    else:

                        st.success(
                            f"Found {image_count} Sentinel-2 images."
                        )

                        satellite_layers = (
                            prepare_satellite_visualization(image)
                        )

                        rgb = satellite_layers["RGB"]

                        st.info(
                            "RGB image and visualization "
                            "parameters prepared."
                        )

                        display_satellite_preview(
                            rgb["image"],
                            rgb["vis"],
                            aoi_geometry
                        )

                except Exception as error:

                    st.error(
                        f"Satellite preparation failed: {error}"
                    )

    

    if st.button(
        "Load satellite data",
        type="primary"
    ):

        if start_date > end_date:

            st.error(
                "Start date must be earlier than or equal to end date."
            )

            return

        if not selected_layers:

            st.warning(
                "Please select at least one satellite layer."
            )

            return

        with st.spinner(
            "Retrieving Sentinel-2 imagery from Google Earth Engine..."
        ):

            try:

                image, image_count = get_sentinel2_image(
                    aoi_geometry,
                    start_date,
                    end_date,
                    cloud_cover
                )

                if image is None:

                    st.warning(
                        "No Sentinel-2 images found for the "
                        "selected period and cloud cover."
                    )

                    return

                st.success(
                    f"Satellite imagery loaded successfully. "
                    f"Images used: {image_count}"
                )

                # Create map
                map_view = folium.Map(
                    location=[latitude, longitude],
                    zoom_start=15,
                    tiles="OpenStreetMap"
                )

                # -----------------------------------
                # SENTINEL Bands and Indices
                # -----------------------------------

                satellite_indices = calculate_satellite_indices(image)

                for layer_name in selected_layers:

                    if layer_name not in satellite_indices:
                        st.warning(
                            f"Layer {layer_name} is not available."
                        )
                        continue

                    layer_image = satellite_indices[layer_name]

                    visualization = SATELLITE_VIS[layer_name]

                    map_id = layer_image.getMapId(
                        visualization
                    )

                    folium.TileLayer(
                        tiles=map_id["tile_fetcher"].url_format,
                        attr="Google Earth Engine",
                        name=layer_name,
                        overlay=True,
                        control=True,
                        show=(layer_name == selected_layers[0])
                    ).add_to(map_view)

                
                # -----------------------------------
                # AOI boundary
                # -----------------------------------

                polygon_latlon = [
                    [
                        aoi_data[point]["lat"],
                        aoi_data[point]["lon"]
                    ]
                    for point in [
                        "AOI_p1",
                        "AOI_p2",
                        "AOI_p3",
                        "AOI_p4"
                    ]
                ]

                folium.Polygon(
                    locations=polygon_latlon,
                    color="red",
                    weight=3,
                    fill=False,
                    tooltip="Area of Interest"
                ).add_to(map_view)

                # AOI center marker
                folium.CircleMarker(
                    location=[latitude, longitude],
                    radius=5,
                    color="red",
                    fill=True,
                    fill_color="red",
                    tooltip="AOI Center"
                ).add_to(map_view)

                # Zoom to AOI
                map_view.fit_bounds(polygon_latlon)

                # Layer control
                folium.LayerControl(
                    collapsed=False
                ).add_to(map_view)

                # Display map
                st.subheader("Satellite imagery")

                folium_static(
                    map_view,
                    width=1000,
                    height=600
                )

            except Exception as error:

                st.error(
                    f"Satellite query failed: {error}"
                )


def prepare_satellite_visualization(image):

    """
    Prepare Sentinel-2 RGB and NDVI visualizations.
    """

    # True-color Sentinel-2 bands
    rgb_vis = {
        "bands": ["B4", "B3", "B2"],
        "min": 0,
        "max": 3000,
        "gamma": 1.2
    }

    # Prepare RGB image
    rgb_image = image.select(
        ["B4", "B3", "B2"]
    )

    # Calculate NDVI
    ndvi_image = image.normalizedDifference(
        ["B8", "B4"]
    ).rename("NDVI")

    # NDVI visualization parameters
    ndvi_vis = {
        "min": -1,
        "max": 1,
        "palette": [
            "blue",
            "white",
            "yellow",
            "green",
            "darkgreen"
        ]
    }

    return {
        "RGB": {
            "image": rgb_image,
            "vis": rgb_vis
        },
        "NDVI": {
            "image": ndvi_image,
            "vis": ndvi_vis
        }
    }

def display_satellite_preview(
    image,
    visualization,
    aoi_geometry
):

    """
    Display an Earth Engine satellite preview
    in Streamlit.
    """

    try:

        preview_url = image.getThumbURL({
            **visualization,
            "region": aoi_geometry,
            "dimensions": 800,
            "format": "png"
        })

        st.image(
            preview_url,
            caption="Satellite imagery preview",
            use_container_width=True
        )

        return True

    except Exception as error:

        st.error(
            f"Satellite preview failed: {error}"
        )

        return False







def main() -> None:
    st.set_page_config(
        page_title="Citizen Science Environmental Investigation",
        page_icon="🌧️",
        layout="wide"
    )

    # -----------------------------------
    # Google Earth Engine authentication
    # -----------------------------------

    with st.sidebar:
        st.header("Google Earth Engine")

        try:
            init_ee()

            project_id = str(
                st.secrets["earthengine"]["project_id"]
            ).strip()

            st.session_state["gee_project_id"] = project_id

            st.success(f"Connected project: {project_id}")

        except Exception as error:
            st.error(f"Could not initialize Earth Engine: {error}")
            st.stop()

        with st.expander("One-time authentication setup"):
            st.markdown(
                "Add the Earth Engine Cloud project ID and "
                "service-account credentials to Streamlit secrets "
                "under `[earthengine]` before starting the app."
            )

    # -----------------------------------
    # Main application
    # -----------------------------------

    st.title("Citizen Science Environmental Investigation")

    st.write(
        "Explore environmental conditions and investigate "
        "different processes affecting water systems."
    )

    st.divider()

    # -----------------------------------
    # Investigation selection
    # -----------------------------------

    st.subheader("What would you like to investigate?")

    investigation = st.radio(
        "Select an investigation type",
        options=["Flood", "Others"],
        horizontal=True,
        key="investigation_type"
    )

    st.divider()

    # -----------------------------------
    # Investigation 1: Flood
    # -----------------------------------

    if investigation == "Flood":

        st.header("🌊 Flood Investigation")

        st.write(
            "Explore ERA5-Land precipitation data "
            "for selected areas of interest."
        )

        analysis_tab, survey_tab = st.tabs(
            ["Precipitation analysis", "Survey"]
        )

        with analysis_tab:
            render_analysis()

        with survey_tab:
            render_survey()

    # -----------------------------------
    # Investigation 2: Others
    # -----------------------------------

    elif investigation == "Others":

        render_other_investigation()



if __name__ == "__main__":
    main()
